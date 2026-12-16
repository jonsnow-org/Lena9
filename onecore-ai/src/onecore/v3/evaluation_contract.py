from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class CheckpointProvenance:
    path: str
    sha256: str
    size_bytes: int
    global_step: int | None = None
    verified: bool = True
    reason: str = "ok"


@dataclass(frozen=True)
class MetricAggregate:
    mean: float
    std: float
    min: float
    max: float
    n_seeds: int


@dataclass(frozen=True)
class GuardedVerificationConfig:
    num_candidates: int = 128
    horizon: int = 5
    topk: int = 16
    sigma: float = 0.25


@dataclass(frozen=True)
class GuardedSelectionResult:
    selected_index: int
    selected_candidate: Any
    selected_score: float
    topk_indices: list[int]
    valid_count: int


@dataclass(frozen=True)
class EvalIsolationReport:
    train_count: int
    eval_count: int
    overlap_count: int
    overlapping_samples: list[str]
    isolated: bool


def compute_file_sha256(path: str | Path, *, chunk_size: int = 1024 * 1024) -> str:
    file_path = Path(path)
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def verify_checkpoint_provenance(
    path: str | Path,
    *,
    expected_sha256: str | None = None,
    global_step: int | None = None,
) -> CheckpointProvenance:
    file_path = Path(path)
    if not file_path.is_file():
        return CheckpointProvenance(
            path=str(file_path),
            sha256="",
            size_bytes=0,
            global_step=global_step,
            verified=False,
            reason="missing_file",
        )
    size_bytes = file_path.stat().st_size
    actual_sha = compute_file_sha256(file_path)
    if expected_sha256 is not None and actual_sha.lower() != expected_sha256.lower():
        return CheckpointProvenance(
            path=str(file_path),
            sha256=actual_sha,
            size_bytes=size_bytes,
            global_step=global_step,
            verified=False,
            reason="sha256_mismatch",
        )
    return CheckpointProvenance(
        path=str(file_path),
        sha256=actual_sha,
        size_bytes=size_bytes,
        global_step=global_step,
        verified=True,
        reason="ok",
    )


def aggregate_multi_seed_metrics(
    seed_results: Sequence[Mapping[str, float | int]],
) -> dict[str, MetricAggregate]:
    if not seed_results:
        return {}
    keys = sorted({k for row in seed_results for k in row.keys()})
    summary: dict[str, MetricAggregate] = {}
    for key in keys:
        vals = [float(row[key]) for row in seed_results if key in row]
        if not vals:
            continue
        n = len(vals)
        mean = sum(vals) / n
        var = sum((v - mean) ** 2 for v in vals) / n
        summary[key] = MetricAggregate(
            mean=mean,
            std=math.sqrt(var),
            min=min(vals),
            max=max(vals),
            n_seeds=n,
        )
    return summary


def select_guarded_candidate(
    candidates: Sequence[Any],
    scores: Sequence[float],
    valid_mask: Sequence[bool] | None = None,
    config: GuardedVerificationConfig | None = None,
) -> GuardedSelectionResult:
    cfg = config or GuardedVerificationConfig()
    if len(candidates) != len(scores) or not candidates:
        raise ValueError("candidates and scores must be non-empty and of equal length")
    if valid_mask is not None and len(valid_mask) != len(candidates):
        raise ValueError("valid_mask length must match candidates length")

    indexed: list[tuple[int, float]] = []
    for idx, score in enumerate(scores):
        if valid_mask is None or valid_mask[idx]:
            indexed.append((idx, float(score)))
    if not indexed:
        raise ValueError("No valid candidates available for guarded selection")

    indexed.sort(key=lambda item: item[1], reverse=True)
    topk_indices = [idx for idx, _ in indexed[: max(1, cfg.topk)]]
    best_idx, best_score = indexed[0]
    return GuardedSelectionResult(
        selected_index=best_idx,
        selected_candidate=candidates[best_idx],
        selected_score=best_score,
        topk_indices=topk_indices,
        valid_count=len(indexed),
    )


def _normalize_prompt(text: str) -> str:
    return " ".join(text.strip().lower().split())


def audit_eval_isolation(
    train_prompts: Sequence[str],
    eval_prompts: Sequence[str],
) -> EvalIsolationReport:
    train_norm = {_normalize_prompt(p) for p in train_prompts if p.strip()}
    overlaps: list[str] = []
    for prompt in eval_prompts:
        if _normalize_prompt(prompt) in train_norm:
            overlaps.append(prompt)
    return EvalIsolationReport(
        train_count=len(train_prompts),
        eval_count=len(eval_prompts),
        overlap_count=len(overlaps),
        overlapping_samples=overlaps,
        isolated=(len(overlaps) == 0),
    )
