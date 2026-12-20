"""Clean-room, zero-dependency local audio studio orchestrator."""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

STUDIO_ID = "OneCoreV3AudioStudio/1.0"
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!؟?\n])\s+")


class AudioStudioError(ValueError):
    pass


class VoiceConsentError(AudioStudioError):
    pass


class EngineUnavailableError(RuntimeError):
    pass


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


@dataclasses.dataclass(frozen=True)
class VoiceProfile:
    profile_id: str
    speaker_label: str
    language: str
    consent_granted: bool
    consent_reference: str
    sample_sha256: str | None = None
    style_description: str = ""
    created_at_utc: str = dataclasses.field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "VoiceProfile":
        return cls(
            profile_id=str(data["profile_id"]),
            speaker_label=str(data["speaker_label"]),
            language=str(data["language"]),
            consent_granted=bool(data["consent_granted"]),
            consent_reference=str(data["consent_reference"]),
            sample_sha256=data.get("sample_sha256"),
            style_description=str(data.get("style_description", "")),
            created_at_utc=str(data.get("created_at_utc", _utc_now_iso())),
        )


class VoiceProfileRegistry:
    def __init__(self, registry_path: str | Path | None = None) -> None:
        self.registry_path = Path(registry_path) if registry_path is not None else None
        self._profiles: dict[str, VoiceProfile] = {}
        if self.registry_path is not None and self.registry_path.is_file():
            self._load()

    def _load(self) -> None:
        assert self.registry_path is not None
        data = json.loads(self.registry_path.read_text(encoding="utf-8"))
        for pid, item in (data.get("profiles") or {}).items():
            self._profiles[pid] = VoiceProfile.from_dict(item)

    def _save(self) -> None:
        if self.registry_path is None:
            return
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "studio": STUDIO_ID,
            "updated_at_utc": _utc_now_iso(),
            "profiles": {pid: p.to_dict() for pid, p in sorted(self._profiles.items())},
        }
        tmp = self.registry_path.with_suffix(self.registry_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.registry_path)

    def register(self, profile_id: str, speaker_label: str, *, language: str = "ar",
                 consent_granted: bool, consent_reference: str,
                 reference_audio_bytes: bytes | None = None, style_description: str = "") -> VoiceProfile:
        if not consent_granted or not consent_reference.strip():
            raise VoiceConsentError("Explicit consent (consent_granted=True and consent_reference) is required.")
        sample_hash = _sha256_bytes(reference_audio_bytes) if reference_audio_bytes is not None else None
        profile = VoiceProfile(profile_id.strip(), speaker_label.strip(), language.strip() or "und",
                               True, consent_reference.strip(), sample_hash, style_description.strip())
        self._profiles[profile.profile_id] = profile
        self._save()
        return profile

    def require_consented(self, profile_id: str) -> VoiceProfile:
        if profile_id not in self._profiles:
            raise AudioStudioError(f"Voice profile not found: {profile_id}")
        profile = self._profiles[profile_id]
        if not profile.consent_granted:
            raise VoiceConsentError(f"Voice profile '{profile_id}' lacks active consent.")
        return profile

    def remove(self, profile_id: str) -> bool:
        if profile_id not in self._profiles:
            return False
        del self._profiles[profile_id]
        self._save()
        return True

    def list_profiles(self) -> list[str]:
        return sorted(self._profiles.keys())


@dataclasses.dataclass(frozen=True)
class DubbingSegment:
    index: int
    start_sec: float
    end_sec: float
    text: str
    estimated_chars_per_sec: float
    target_speed_factor: float
    needs_condensation: bool


def split_for_narration(text: str, *, max_chars: int = 400) -> list[str]:
    if max_chars < 20:
        raise AudioStudioError("max_chars must be at least 20.")
    stripped = text.strip()
    if not stripped:
        return []
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(stripped) if s.strip()]
    chunks: list[str] = []
    current = ""
    for sent in sentences:
        if len(sent) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(sent[i : i + max_chars] for i in range(0, len(sent), max_chars))
            continue
        candidate = f"{current} {sent}".strip() if current else sent
        if len(candidate) <= max_chars:
            current = candidate
        else:
            chunks.append(current)
            current = sent
    if current:
        chunks.append(current)
    return chunks


def build_dubbing_timeline(segments: Sequence[tuple[float, float, str]], *,
                           comfortable_chars_per_sec: float = 15.0) -> list[DubbingSegment]:
    if comfortable_chars_per_sec <= 0:
        raise AudioStudioError("comfortable_chars_per_sec must be positive.")
    timeline: list[DubbingSegment] = []
    prev_end = 0.0
    for idx, (start, end, txt) in enumerate(segments):
        s, e = float(start), float(end)
        if s < 0 or e <= s:
            raise AudioStudioError(f"Invalid dubbing segment bounds at index {idx}: ({s}, {e}).")
        if idx > 0 and s < prev_end:
            raise AudioStudioError(f"Overlapping dubbing segment at index {idx}: {s} < {prev_end}.")
        prev_end = e
        clean_txt = txt.strip()
        cps = len(clean_txt) / (e - s)
        factor = cps / comfortable_chars_per_sec
        timeline.append(DubbingSegment(idx, s, e, clean_txt, round(cps, 2), round(factor, 2), factor > 1.25))
    return timeline


class SpeechEngineAdapter(Protocol):
    name: str
    device: str
    def synthesize(self, text: str, *, profile: VoiceProfile) -> bytes: ...


class AudioStudio:
    def __init__(self, registry: VoiceProfileRegistry, engines: Sequence[SpeechEngineAdapter] = (), *,
                 safety_fn: Callable[[Any], Mapping[str, Any]] | None = None) -> None:
        self.registry, self.engines, self.safety_fn = registry, list(engines), safety_fn

    def _check_safety(self, text: str) -> None:
        if self.safety_fn is not None:
            verdict = self.safety_fn(text)
            if not verdict.get("allowed", True):
                raise AudioStudioError(f"Narration text blocked by safety veto: {verdict.get('matched')}")

    def select_verified_engine(self, *, probe_text: str = "test") -> SpeechEngineAdapter:
        if not self.engines:
            raise EngineUnavailableError("No speech engine adapters are registered.")
        probe = VoiceProfile("__probe__", "probe", "en", True, "internal-engine-probe")
        for engine in self.engines:
            try:
                sample = engine.synthesize(probe_text, profile=probe)
                if isinstance(sample, (bytes, bytearray)) and len(sample) > 0:
                    return engine
            except Exception:
                continue
        raise EngineUnavailableError("All registered speech engine adapters failed probing.")

    def narrate_batch(self, text: str, *, profile_id: str, max_chars_per_chunk: int = 400) -> dict[str, Any]:
        t0 = time.monotonic()
        profile = self.registry.require_consented(profile_id)
        self._check_safety(text)
        chunks = split_for_narration(text, max_chars=max_chars_per_chunk)
        if not chunks:
            return {"studio": STUDIO_ID, "profile_id": profile.profile_id, "chunks": [], "total_bytes": 0}
        engine = self.select_verified_engine()
        items: list[dict[str, Any]] = []
        total_bytes = 0
        for idx, chunk in enumerate(chunks):
            audio = engine.synthesize(chunk, profile=profile)
            total_bytes += len(audio)
            items.append({"index": idx, "text_sha256": _sha256_text(chunk), "audio_sha256": _sha256_bytes(audio),
                          "audio_bytes": len(audio), "char_count": len(chunk)})
        return {"studio": STUDIO_ID, "engine": engine.name, "device": engine.device, "profile_id": profile.profile_id,
                "language": profile.language, "chunk_count": len(items), "total_bytes": total_bytes,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2), "chunks": items}
