"""CPU-friendly SwiGLU donor discovery and architectural ranking utilities."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Sequence

HF_MODELS_API_URL = "https://huggingface.co/api/models"

SWIGLU_COMPATIBLE_ARCHITECTURES = frozenset(
    {
        "qwen3",
        "qwen2",
        "llama",
        "smollm2",
        "smollm",
        "mistral",
        "gemma",
        "gemma2",
    }
)

CURATED_CPU_SWIGLU_DONORS: list[dict[str, Any]] = [
    {
        "model_id": "Qwen/Qwen3-0.6B-Base",
        "architecture": "qwen3",
        "activation": "silu",
        "swiglu": True,
        "param_count": 600_000_000,
        "hidden_size": 1024,
        "intermediate_size": 3072,
        "num_hidden_layers": 28,
        "cpu_compatible": True,
        "source": "curated",
    },
    {
        "model_id": "Qwen/Qwen2.5-0.5B",
        "architecture": "qwen2",
        "activation": "silu",
        "swiglu": True,
        "param_count": 494_032_768,
        "hidden_size": 896,
        "intermediate_size": 4864,
        "num_hidden_layers": 24,
        "cpu_compatible": True,
        "source": "curated",
    },
    {
        "model_id": "HuggingFaceTB/SmolLM2-360M",
        "architecture": "llama",
        "activation": "silu",
        "swiglu": True,
        "param_count": 361_821_120,
        "hidden_size": 960,
        "intermediate_size": 2560,
        "num_hidden_layers": 32,
        "cpu_compatible": True,
        "source": "curated",
    },
    {
        "model_id": "HuggingFaceTB/SmolLM2-135M",
        "architecture": "llama",
        "activation": "silu",
        "swiglu": True,
        "param_count": 134_515_008,
        "hidden_size": 576,
        "intermediate_size": 1536,
        "num_hidden_layers": 30,
        "cpu_compatible": True,
        "source": "curated",
    },
    {
        "model_id": "TinyLlama/TinyLlama-1.1B-Chat-v1.0",
        "architecture": "llama",
        "activation": "silu",
        "swiglu": True,
        "param_count": 1_100_048_384,
        "hidden_size": 2048,
        "intermediate_size": 5632,
        "num_hidden_layers": 22,
        "cpu_compatible": True,
        "source": "curated",
    },
]


def _estimate_cpu_ram_gb(param_count: int | None, bytes_per_param: float = 2.0) -> float:
    """Estimate CPU memory footprint in GiB (bf16/fp16 weights + overhead)."""
    if not param_count or param_count <= 0:
        return 4.0
    raw_gb = (param_count * bytes_per_param) / (1024 ** 3)
    return round(raw_gb * 1.2, 3)


def _infer_architecture(item: dict[str, Any]) -> str:
    config = item.get("config") or {}
    model_type = config.get("model_type")
    if isinstance(model_type, str) and model_type.strip():
        return model_type.strip().lower()
    archs = config.get("architectures")
    if isinstance(archs, list) and archs:
        return str(archs[0]).lower()
    tags = [str(t).lower() for t in (item.get("tags") or [])]
    for arch in SWIGLU_COMPATIBLE_ARCHITECTURES:
        if any(arch in tag for tag in tags):
            return arch
    model_id = str(item.get("id") or item.get("modelId") or "").lower()
    for arch in SWIGLU_COMPATIBLE_ARCHITECTURES:
        if arch in model_id:
            return arch
    return "unknown"


def _extract_param_count(item: dict[str, Any]) -> int | None:
    safetensors = item.get("safetensors")
    if isinstance(safetensors, dict):
        total = safetensors.get("total")
        if isinstance(total, (int, float)) and total > 0:
            return int(total)
    param_count = item.get("param_count")
    if isinstance(param_count, (int, float)) and param_count > 0:
        return int(param_count)
    return None


def _is_swiglu_compatible(item: dict[str, Any], architecture: str) -> bool:
    if item.get("swiglu") is True:
        return True
    config = item.get("config") or {}
    hidden_act = str(config.get("hidden_act") or item.get("activation") or "").lower()
    if hidden_act in {"silu", "swiglu", "geglu"}:
        return True
    return any(arch in architecture for arch in SWIGLU_COMPATIBLE_ARCHITECTURES)


def _normalize_hf_candidate(item: dict[str, Any]) -> dict[str, Any] | None:
    model_id = item.get("id") or item.get("modelId") or item.get("model_id")
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    architecture = _infer_architecture(item)
    if not _is_swiglu_compatible(item, architecture):
        return None
    param_count = _extract_param_count(item)
    config = item.get("config") or {}
    hidden_size = config.get("hidden_size") or item.get("hidden_size")
    intermediate_size = config.get("intermediate_size") or item.get("intermediate_size")
    num_layers = config.get("num_hidden_layers") or item.get("num_hidden_layers")
    return {
        "model_id": model_id.strip(),
        "architecture": architecture,
        "activation": str(config.get("hidden_act") or item.get("activation") or "silu").lower(),
        "swiglu": True,
        "param_count": param_count,
        "hidden_size": int(hidden_size) if isinstance(hidden_size, (int, float)) else None,
        "intermediate_size": int(intermediate_size) if isinstance(intermediate_size, (int, float)) else None,
        "num_hidden_layers": int(num_layers) if isinstance(num_layers, (int, float)) else None,
        "cpu_compatible": True,
        "downloads": int(item.get("downloads") or 0),
        "source": "huggingface_api",
    }


def _curated_fallback(max_params: int, limit: int) -> list[dict[str, Any]]:
    filtered = [
        dict(donor)
        for donor in CURATED_CPU_SWIGLU_DONORS
        if donor.get("param_count") is None or int(donor["param_count"]) <= max_params
    ]
    return filtered[: max(0, limit)]


def discover_hf_swiglu_donors(
    max_params: int = 1_200_000_000,
    limit: int = 10,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    """Discover CPU-sized SwiGLU donor models via Hugging Face API with curated fallback."""
    if limit <= 0:
        return []

    params = urllib.parse.urlencode(
        {
            "pipeline_tag": "text-generation",
            "sort": "downloads",
            "direction": "-1",
            "limit": str(max(limit * 5, 25)),
            "full": "true",
        }
    )
    url = f"{HF_MODELS_API_URL}?{params}"
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "onecore-v3-donor-discovery/1.0"},
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, list):
            return _curated_fallback(max_params=max_params, limit=limit)

        discovered: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for item in payload:
            if not isinstance(item, dict):
                continue
            normalized = _normalize_hf_candidate(item)
            if normalized is None:
                continue
            param_count = normalized.get("param_count")
            if param_count is None or param_count > max_params:
                continue
            if normalized["model_id"] in seen_ids:
                continue
            seen_ids.add(normalized["model_id"])
            discovered.append(normalized)
            if len(discovered) >= limit:
                break

        if not discovered:
            return _curated_fallback(max_params=max_params, limit=limit)
        return discovered
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, json.JSONDecodeError):
        return _curated_fallback(max_params=max_params, limit=limit)


def rank_donor_candidates(
    candidates: Sequence[dict[str, Any]],
    target_width: int = 1024,
    target_intermediate: int = 2730,
) -> list[dict[str, Any]]:
    """Rank donor candidates by SwiGLU architectural fit and CPU memory footprint."""
    safe_width = max(1, int(target_width))
    safe_intermediate = max(1, int(target_intermediate))

    scored: list[dict[str, Any]] = []
    for candidate in candidates:
        entry = dict(candidate)
        arch = str(entry.get("architecture") or "").lower()
        swiglu_ok = _is_swiglu_compatible(entry, arch)

        hidden_size = entry.get("hidden_size")
        intermediate_size = entry.get("intermediate_size")
        width_penalty = (
            abs(int(hidden_size) - safe_width) / safe_width
            if isinstance(hidden_size, (int, float)) and hidden_size > 0
            else 1.0
        )
        inter_penalty = (
            abs(int(intermediate_size) - safe_intermediate) / safe_intermediate
            if isinstance(intermediate_size, (int, float)) and intermediate_size > 0
            else 1.0
        )
        arch_mismatch = round((width_penalty * 0.55) + (inter_penalty * 0.45), 4)

        param_count = entry.get("param_count")
        cpu_ram_gb = _estimate_cpu_ram_gb(int(param_count) if isinstance(param_count, (int, float)) else None)
        memory_penalty = round(min(cpu_ram_gb / 4.0, 2.0), 4)
        swiglu_penalty = 0.0 if swiglu_ok else 5.0

        total_cost = round(arch_mismatch + (0.25 * memory_penalty) + swiglu_penalty, 4)
        compatibility_score = round(1.0 / (1.0 + total_cost), 4)

        entry["swiglu"] = swiglu_ok
        entry["estimated_cpu_ram_gb"] = cpu_ram_gb
        entry["arch_mismatch_score"] = arch_mismatch
        entry["compatibility_score"] = compatibility_score
        entry["_sort_cost"] = total_cost
        scored.append(entry)

    scored.sort(key=lambda item: (item["_sort_cost"], item["estimated_cpu_ram_gb"], item.get("model_id", "")))
    for idx, item in enumerate(scored, start=1):
        item.pop("_sort_cost", None)
        item["rank"] = idx
    return scored
