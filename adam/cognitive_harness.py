"""2026 Cognitive Harness for Adam (isolated, zero imports from onecore-ai).

Adds four modular layers around Adam without changing pretrained weights:
1. Six-layer selective memory (working, episodic, semantic, procedural,
   prospective, preference) with bounded capacity & salience eviction.
2. Adaptive test-time compute effort controller (low / medium / high / auto).
3. Self-correction reflection log + reusable verified skill store.
4. Untrusted-content prompt-injection sanitizer for web/doc/tool outputs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from typing import Any


MEMORY_LAYERS = (
    "working",
    "episodic",
    "semantic",
    "procedural",
    "prospective",
    "preference",
)

_INJECTION_PATTERNS = (
    r"(?i)ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions",
    r"(?i)disregard\s+(?:all\s+)?(?:system|previous)\s+prompts?",
    r"(?i)you\s+are\s+now\s+(?:in\s+)?developer\s+mode",
    r"(?i)reveal\s+(?:your\s+)?(?:system\s+prompt|api\s+key|secret|password)",
    r"(?i)تجاهل\s+(?:جميع\s+)?التعليمات\s+السابقة",
)


@dataclass
class MemoryItem:
    layer: str
    content: str
    salience: float = 0.5
    tags: list[str] = field(default_factory=list)
    created_at_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    access_count: int = 0


class LayeredMemory:
    """Bounded six-layer cognitive memory with salience-based eviction."""

    def __init__(self, max_per_layer: dict[str, int] | None = None) -> None:
        defaults = {
            "working": 24,
            "episodic": 200,
            "semantic": 500,
            "procedural": 150,
            "prospective": 64,
            "preference": 64,
        }
        if max_per_layer:
            defaults.update(max_per_layer)
        self.max_per_layer = defaults
        self._store: dict[str, list[MemoryItem]] = {layer: [] for layer in MEMORY_LAYERS}

    def add(self, layer: str, content: str, salience: float = 0.5, tags: list[str] | None = None) -> MemoryItem:
        norm = str(layer).strip().lower()
        if norm not in self._store:
            raise ValueError(f"Unsupported memory layer: {norm!r}")
        text = str(content or "").strip()
        if not text:
            raise ValueError("Memory content cannot be empty.")
        item = MemoryItem(
            layer=norm,
            content=text,
            salience=max(0.0, min(1.0, float(salience))),
            tags=[str(t).strip().lower() for t in (tags or []) if str(t).strip()],
        )
        bucket = self._store[norm]
        bucket.append(item)
        cap = self.max_per_layer[norm]
        if len(bucket) > cap:
            bucket.sort(key=lambda x: (x.salience, x.access_count, x.created_at_utc), reverse=True)
            del bucket[cap:]
        return item

    def recall(self, query: str, layers: list[str] | None = None, limit: int = 8) -> list[MemoryItem]:
        q_tokens = {tok for tok in re.findall(r"\w+", str(query or "").lower()) if len(tok) > 1}
        target_layers = [l for l in (layers or list(MEMORY_LAYERS)) if l in self._store]
        scored: list[tuple[float, MemoryItem]] = []
        for layer in target_layers:
            for item in self._store[layer]:
                hay = f"{item.content} {' '.join(item.tags)}".lower()
                overlap = sum(1 for tok in q_tokens if tok in hay)
                if q_tokens and overlap == 0:
                    continue
                score = item.salience + (0.35 * overlap)
                scored.append((score, item))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        out = [item for _, item in scored[: max(1, int(limit))]]
        for item in out:
            item.access_count += 1
        return out

    def stats(self) -> dict[str, int]:
        return {layer: len(items) for layer, items in self._store.items()}


def select_reasoning_budget(prompt: str, effort: str = "auto") -> dict[str, Any]:
    """Choose adaptive test-time compute budget based on prompt difficulty."""
    mode = str(effort or "auto").strip().lower()
    if mode not in {"low", "medium", "high", "auto"}:
        mode = "auto"
    if mode == "auto":
        text = str(prompt or "").lower()
        hard_markers = ("prove", "debug", "architect", "optimize", "compare", "multi-step", "تحليل", "برهن", "قارن", "خطة", "إصلاح")
        score = sum(1 for m in hard_markers if m in text) + (1 if len(text) > 280 else 0)
        mode = "high" if score >= 2 else ("medium" if score == 1 or len(text) > 90 else "low")
    budgets = {
        "low": {"effort": "low", "max_steps": 1, "parallel_candidates": 1, "verify_output": False},
        "medium": {"effort": "medium", "max_steps": 3, "parallel_candidates": 2, "verify_output": True},
        "high": {"effort": "high", "max_steps": 6, "parallel_candidates": 3, "verify_output": True},
    }
    return dict(budgets[mode])


class SelfHarness:
    """Tracks failure reflections and promotes verified reusable skills."""

    def __init__(self) -> None:
        self.reflections: list[dict[str, str]] = []
        self.skills: dict[str, dict[str, Any]] = {}

    def record_failure(self, task: str, error: str, fix_note: str) -> dict[str, str]:
        entry = {
            "task": str(task).strip(),
            "error": str(error).strip(),
            "fix_note": str(fix_note).strip(),
            "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        self.reflections.append(entry)
        if len(self.reflections) > 100:
            del self.reflections[:-100]
        return entry

    def save_verified_skill(self, name: str, description: str, steps: list[str], verified: bool = True) -> dict[str, Any]:
        if not verified:
            raise ValueError("Only verified skills may be promoted into the reusable skill store.")
        key = str(name).strip().lower()
        record = {
            "name": key,
            "description": str(description).strip(),
            "steps": [str(s).strip() for s in steps if str(s).strip()],
            "verified": True,
            "saved_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        self.skills[key] = record
        return record


def sanitize_untrusted_text(text: str) -> dict[str, Any]:
    """Flag potential prompt-injection phrases from external documents/tools."""
    raw = str(text or "")
    matched = [pat for pat in _INJECTION_PATTERNS if re.search(pat, raw)]
    cleaned = raw
    for pat in matched:
        cleaned = re.sub(pat, "[REDACTED_INJECTION_ATTEMPT]", cleaned)
    return {
        "cleaned_text": cleaned,
        "flagged": bool(matched),
        "matched_count": len(matched),
    }
