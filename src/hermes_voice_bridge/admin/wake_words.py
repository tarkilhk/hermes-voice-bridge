"""Wake-word model catalog and custom microWakeWord v2 storage for Voice PE speakers.

Stores only public TFLite wake-word models and manifests (zero credentials, zero recordings).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MAX_TFLITE_BYTES = 512 * 1024  # 512 KB cap for ESP32-S3 microWakeWord v2 streaming models
_SAFE_MODEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


@dataclass(frozen=True, slots=True)
class WakeWordModelInfo:
    """Metadata describing a built-in or user-uploaded microWakeWord v2 model."""

    model_id: str
    wake_word: str
    builtin: bool
    probability_cutoff: float = 0.90
    sliding_window_size: int = 5
    tensor_arena_size: int = 30000
    sha256: str | None = None
    size_bytes: int | None = None

    def to_public_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.model_id,
            "wake_word": self.wake_word,
            "builtin": self.builtin,
            "probability_cutoff": round(self.probability_cutoff, 3),
            "sliding_window_size": self.sliding_window_size,
            "tensor_arena_size": self.tensor_arena_size,
        }
        if not self.builtin:
            out["model_url"] = f"/api/wake-words/{self.model_id}/model.tflite"
            out["sha256"] = self.sha256
            out["size_bytes"] = self.size_bytes
        return out

    def to_device_command_params(self) -> dict[str, Any]:
        params: dict[str, Any] = {
            "wake_word_id": self.model_id,
            "wake_word": self.wake_word,
            "builtin": self.builtin,
        }
        if not self.builtin:
            params["model_url"] = f"/api/wake-words/{self.model_id}/model.tflite"
            params["probability_cutoff"] = round(self.probability_cutoff, 3)
            params["sliding_window_size"] = self.sliding_window_size
            params["tensor_arena_size"] = self.tensor_arena_size
            if self.sha256:
                params["sha256"] = self.sha256
        return params


BUILTIN_WAKE_WORDS: tuple[WakeWordModelInfo, ...] = (
    WakeWordModelInfo(
        model_id="hey_alfred",
        wake_word="Hey Alfred",
        builtin=True,
        probability_cutoff=0.60,
        sliding_window_size=3,
        tensor_arena_size=30000,
    ),
    WakeWordModelInfo(
        model_id="hey_hermes",
        wake_word="Hey Hermes",
        builtin=True,
        probability_cutoff=0.92,
        sliding_window_size=5,
        tensor_arena_size=30000,
    ),
    WakeWordModelInfo(
        model_id="okay_nabu",
        wake_word="Okay Nabu",
        builtin=True,
        probability_cutoff=0.85,
        sliding_window_size=5,
        tensor_arena_size=22860,
    ),
    WakeWordModelInfo(
        model_id="hey_jarvis",
        wake_word="Hey Jarvis",
        builtin=True,
        probability_cutoff=0.97,
        sliding_window_size=5,
        tensor_arena_size=22860,
    ),
    WakeWordModelInfo(
        model_id="hey_mycroft",
        wake_word="Hey Mycroft",
        builtin=True,
        probability_cutoff=0.99,
        sliding_window_size=5,
        tensor_arena_size=22860,
    ),
)

BUILTIN_WAKE_WORD_MAP: dict[str, WakeWordModelInfo] = {
    m.model_id: m for m in BUILTIN_WAKE_WORDS
}


def slugify_model_id(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", raw.strip().lower()).strip("_")
    return slug[:48]


class WakeWordLibrary:
    """Manages built-in and custom user-uploaded microWakeWord v2 models."""

    def __init__(self, storage_dir: str | Path | None = None) -> None:
        self._storage_dir = Path(storage_dir) if storage_dir is not None else None
        self._custom_models: dict[str, WakeWordModelInfo] = {}
        self._custom_blobs: dict[str, bytes] = {}
        self._load_from_disk()

    def _load_from_disk(self) -> None:
        if self._storage_dir is None or not self._storage_dir.is_dir():
            return
        for manifest_path in sorted(self._storage_dir.glob("*.json")):
            model_id = manifest_path.stem
            tflite_path = self._storage_dir / f"{model_id}.tflite"
            if not _SAFE_MODEL_ID_RE.fullmatch(model_id) or not tflite_path.is_file():
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                blob = tflite_path.read_bytes()
                info = self._validate_model_inputs(model_id, manifest, blob)
                self._custom_models[info.model_id] = info
                self._custom_blobs[info.model_id] = blob
            except Exception as exc:
                logger.warning("Skipping invalid wake-word model %s: %s", model_id, exc)

    @staticmethod
    def _validate_model_inputs(
        model_id: str, manifest: dict[str, Any], tflite_bytes: bytes
    ) -> WakeWordModelInfo:
        if not _SAFE_MODEL_ID_RE.fullmatch(model_id):
            raise ValueError(
                "model_id must be 1-48 lowercase alphanumeric/underscore/hyphen characters."
            )
        if model_id in BUILTIN_WAKE_WORD_MAP or model_id == "stop":
            raise ValueError(f"Model ID {model_id!r} is reserved for a built-in wake word.")
        if not isinstance(manifest, dict):
            raise ValueError("manifest must be a JSON object.")
        if manifest.get("type") != "micro":
            raise ValueError("Only microWakeWord manifests (type='micro') are supported.")
        if int(manifest.get("version", 0)) != 2:
            raise ValueError("Only microWakeWord manifest version 2 is supported.")
        wake_word = str(manifest.get("wake_word") or "").strip()
        if not wake_word:
            raise ValueError("manifest.wake_word must be a non-empty string.")
        micro = manifest.get("micro")
        if not isinstance(micro, dict):
            raise ValueError("manifest.micro object is required.")

        cutoff = float(micro.get("probability_cutoff", 0.90))
        if not (0.05 <= cutoff <= 0.999):
            raise ValueError("micro.probability_cutoff must be between 0.05 and 0.999.")
        window = int(micro.get("sliding_window_size", 5))
        if not (1 <= window <= 20):
            raise ValueError("micro.sliding_window_size must be between 1 and 20.")
        arena = int(micro.get("tensor_arena_size", 30000))
        if not (4096 <= arena <= 262144):
            raise ValueError("micro.tensor_arena_size must be between 4096 and 262144 bytes.")

        if not tflite_bytes or len(tflite_bytes) < 16:
            raise ValueError("TFLite binary is empty or truncated.")
        if len(tflite_bytes) > MAX_TFLITE_BYTES:
            raise ValueError(f"TFLite binary exceeds {MAX_TFLITE_BYTES} bytes limit.")
        if tflite_bytes[4:8] != b"TFL3":
            raise ValueError("Invalid TFLite FlatBuffer file (missing TFL3 header).")

        digest = hashlib.sha256(tflite_bytes).hexdigest()
        return WakeWordModelInfo(
            model_id=model_id,
            wake_word=wake_word,
            builtin=False,
            probability_cutoff=cutoff,
            sliding_window_size=window,
            tensor_arena_size=arena,
            sha256=digest,
            size_bytes=len(tflite_bytes),
        )

    def list_models(self) -> list[dict[str, Any]]:
        out = [m.to_public_dict() for m in BUILTIN_WAKE_WORDS]
        for model_id in sorted(self._custom_models):
            out.append(self._custom_models[model_id].to_public_dict())
        return out

    def get_model(self, model_id: str) -> WakeWordModelInfo | None:
        cleaned = model_id.strip()
        if cleaned in BUILTIN_WAKE_WORD_MAP:
            return BUILTIN_WAKE_WORD_MAP[cleaned]
        return self._custom_models.get(cleaned)

    def get_tflite_bytes(self, model_id: str) -> bytes | None:
        return self._custom_blobs.get(model_id.strip())

    def add_custom_model(
        self,
        *,
        manifest: dict[str, Any],
        tflite_b64: str,
        model_id: str | None = None,
    ) -> WakeWordModelInfo:
        try:
            raw_bytes = base64.b64decode(tflite_b64.strip(), validate=True)
        except Exception as exc:
            raise ValueError("tflite_b64 must be valid base64-encoded TFLite data.") from exc

        resolved_id = (
            model_id.strip().lower()
            if isinstance(model_id, str) and model_id.strip()
            else slugify_model_id(str(manifest.get("wake_word") or ""))
        )
        info = self._validate_model_inputs(resolved_id, manifest, raw_bytes)

        self._custom_models[info.model_id] = info
        self._custom_blobs[info.model_id] = raw_bytes

        if self._storage_dir is not None:
            try:
                self._storage_dir.mkdir(parents=True, exist_ok=True)
                (self._storage_dir / f"{info.model_id}.json").write_text(
                    json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                (self._storage_dir / f"{info.model_id}.tflite").write_bytes(raw_bytes)
            except Exception as exc:
                logger.warning("Failed to persist wake-word model %s: %s", info.model_id, exc)

        return info

    def delete_custom_model(self, model_id: str) -> bool:
        cleaned = model_id.strip()
        if cleaned in BUILTIN_WAKE_WORD_MAP:
            raise ValueError("Built-in wake word models cannot be deleted.")
        if cleaned not in self._custom_models:
            return False
        self._custom_models.pop(cleaned, None)
        self._custom_blobs.pop(cleaned, None)
        if self._storage_dir is not None:
            for ext in (".json", ".tflite"):
                p = self._storage_dir / f"{cleaned}{ext}"
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass
        return True
