"""Evaluation contract helpers ported conceptually from OneCore V3.

Pure Python standard-library utilities for checkpoint provenance verification,
multi-seed metric aggregation, guarded candidate selection, and train/eval
isolation auditing.
"""
from __future__ import annotations

import hashlib
import math
import statistics
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

CHUNK_SIZE_BYTES = 1024 * 1024  # 1 MB


def compute_file_sha256(path: str | Path) -> str:
    """Compute lowercase SHA-256 hex digest of a file using 1 MB streaming chunks."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"File not found for SHA-256 computation: {file_path}")
    digest = hashlib.sha256()
    with file_path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK_SIZE_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_checkpoint_provenance(path: str | Path, expected_sha256: str) -> bool:
    """Verify that a checkpoint file exists and matches the expected SHA-256 digest."""
    expected = str(expected_sha256).strip().lower()
    if len(expected) != 64 or any(ch not in "0123456789abcdef" for ch in expected):
        raise ValueError("expected_sha256 must be a 64-character hexadecimal string")
    actual = compute_file_sha256(path)
    if actual != expected:
        raise ValueError(
            f"Checkpoint provenance mismatch for {Path(path)}: "
            f"expected={expected}, actual={actual}"
        )
    return True


def aggregate_multi_seed_metrics(
    seed_results: Sequence[Mapping[str, float]],
    *,
    lower_is_better: Mapping[str, bool] | None = None,
) -> dict[str, dict[str, float | int]]:
    """Aggregate numeric metrics across multiple seeds.

    Returns count, mean, std (0.0 for single seed), min, max, best, and worst
    for each metric key present across seed_results.
    """
    if not seed_results:
        raise ValueError("seed_results must not be empty")
    directions = lower_is_better or {}
    collected: dict[str, list[float]] = {}
    for entry in seed_results:
        if not isinstance(entry, Mapping):
            raise TypeError("Each seed result must be a mapping of metric -> value")
        for key, value in entry.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            num = float(value)
            if not math.isfinite(num):
                raise ValueError(f"Non-finite metric value for '{key}': {value}")
            collected.setdefault(str(key), []).append(num)

    summary: dict[str, dict[str, float | int]] = {}
    for key, values in collected.items():
        mean_val = float(statistics.fmean(values))
        std_val = float(statistics.stdev(values)) if len(values) > 1 else 0.0
        min_val = float(min(values))
        max_val = float(max(values))
        prefer_lower = bool(directions.get(key, True))
        best_val = min_val if prefer_lower else max_val
        worst_val = max_val if prefer_lower else min_val
        summary[key] = {
            "count": len(values),
            "mean": mean_val,
            "std": std_val,
            "min": min_val,
            "max": max_val,
            "best": best_val,
            "worst": worst_val,
        }
    return summary


def select_guarded_candidate(
    candidates: Sequence[Mapping[str, Any]],
    baseline: Mapping[str, Any],
    key: str,
    lower_is_better: bool = True,
) -> Mapping[str, Any]:
    """Select the best candidate that does not regress relative to baseline.

    If no candidate meets or beats the baseline metric on `key`, returns `baseline`.
    """
    if key not in baseline:
        raise KeyError(f"Baseline is missing metric key '{key}'")
    base_val = float(baseline[key])
    if not math.isfinite(base_val):
        raise ValueError(f"Baseline metric '{key}' must be finite")

    eligible: list[tuple[float, int, Mapping[str, Any]]] = []
    for idx, candidate in enumerate(candidates):
        if not isinstance(candidate, Mapping) or key not in candidate:
            continue
        raw = candidate[key]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        val = float(raw)
        if not math.isfinite(val):
            continue
        non_regressing = (val <= base_val) if lower_is_better else (val >= base_val)
        if non_regressing:
            eligible.append((val, idx, candidate))

    if not eligible:
        return baseline

    eligible.sort(key=lambda item: (item[0] if lower_is_better else -item[0], item[1]))
    return eligible[0][2]


def audit_eval_isolation(
    train_ids: Iterable[str],
    eval_ids: Iterable[str],
) -> dict[str, Any]:
    """Audit that train_ids and eval_ids share no overlapping identifiers."""
    train_set = {str(item) for item in train_ids if item is not None and str(item) != ""}
    eval_set = {str(item) for item in eval_ids if item is not None and str(item) != ""}
    overlap = sorted(train_set.intersection(eval_set))
    isolated = len(overlap) == 0
    return {
        "isolated": isolated,
        "train_count": len(train_set),
        "eval_count": len(eval_set),
        "overlap_count": len(overlap),
        "overlap_sample": overlap[:20],
    }
