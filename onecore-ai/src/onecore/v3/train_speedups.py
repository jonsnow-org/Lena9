"""Clean-room training speedup utilities for OneCore V3 (zero architecture/checkpoint changes).

Implements proven, pure-PyTorch optimizations with no external dependencies:
- Sequence packing (`pack_token_sequences`): eliminates wasted padding compute on CPU/GPU/TPU.
- Exact chunked cross-entropy (`chunked_cross_entropy`): reduces peak logit memory on large vocabs.
- Auto-tuned AdamW (`build_fast_adamw`): enables `fused=True` on CUDA and `foreach=True` on CPU.
- Newton-Schulz orthogonalized momentum (`newton_schulz_orthogonalize`): optional Muon-style update
  helper strictly for 2D hidden matrix parameters (excluding embeddings and LM heads).
"""
from __future__ import annotations

from typing import Any, Iterable

import torch
import torch.nn.functional as F


def pack_token_sequences(
    sequences: Iterable[list[int]],
    max_seq_len: int,
    *,
    eos_id: int | None = None,
) -> tuple[list[list[int]], dict[str, float | int]]:
    """Pack variable-length token sequences into dense chunks of up to `max_seq_len`."""
    if max_seq_len < 2:
        raise ValueError("max_seq_len must be >= 2")
    packed: list[list[int]] = []
    cur: list[int] = []
    raw_tokens = 0
    raw_count = 0

    for seq in sequences:
        if not seq:
            continue
        raw_count += 1
        item = list(seq[:max_seq_len])
        if eos_id is not None and item[-1] != eos_id:
            if len(item) < max_seq_len:
                item.append(eos_id)
            else:
                item[-1] = eos_id
        raw_tokens += len(item)
        if cur and len(cur) + len(item) > max_seq_len:
            packed.append(cur)
            cur = []
        cur.extend(item)
        if len(cur) == max_seq_len:
            packed.append(cur)
            cur = []
    if cur:
        packed.append(cur)

    packed_count = len(packed)
    denom = max(1, packed_count * max_seq_len)
    utilization = raw_tokens / float(denom)
    ratio = raw_count / float(max(1, packed_count))
    return packed, {
        "raw_sequences": raw_count,
        "packed_sequences": packed_count,
        "total_tokens": raw_tokens,
        "packing_utilization": round(utilization, 4),
        "batch_compression_ratio": round(ratio, 3),
    }


def chunked_cross_entropy(
    logits: torch.Tensor,
    targets: torch.Tensor,
    *,
    chunk_size: int = 128,
    ignore_index: int = -100,
) -> torch.Tensor:
    """Compute exact mean cross-entropy in sequence chunks to cut peak memory."""
    flat_logits = logits.reshape(-1, logits.size(-1))
    flat_targets = targets.reshape(-1)
    n = flat_targets.numel()
    if n == 0:
        return flat_logits.sum() * 0.0
    valid = (flat_targets != ignore_index).sum()
    if int(valid.item()) == 0:
        return flat_logits.sum() * 0.0
    total_loss = flat_logits.new_zeros((), dtype=torch.float32)
    step = max(1, int(chunk_size))
    for start in range(0, n, step):
        end = min(n, start + step)
        chunk_loss = F.cross_entropy(
            flat_logits[start:end].float(),
            flat_targets[start:end],
            ignore_index=ignore_index,
            reduction="sum",
        )
        total_loss = total_loss + chunk_loss
    return (total_loss / valid.float()).to(dtype=logits.dtype)


def build_fast_adamw(
    params: Iterable[Any],
    *,
    lr: float = 1e-4,
    betas: tuple[float, float] = (0.9, 0.95),
    weight_decay: float = 0.05,
    device_kind: str = "cpu",
) -> torch.optim.AdamW:
    """Build AdamW using the fastest safe backend (`fused` on CUDA, `foreach` on CPU)."""
    param_list = list(params)
    kwargs: dict[str, Any] = {"lr": lr, "betas": betas, "weight_decay": weight_decay}
    if device_kind == "cuda" and torch.cuda.is_available():
        try:
            return torch.optim.AdamW(param_list, fused=True, **kwargs)
        except (TypeError, RuntimeError):
            pass
    if device_kind in ("cpu", "cuda"):
        try:
            return torch.optim.AdamW(param_list, foreach=True, **kwargs)
        except (TypeError, RuntimeError):
            pass
    return torch.optim.AdamW(param_list, **kwargs)


@torch.no_grad()
def newton_schulz_orthogonalize(grad: torch.Tensor, steps: int = 5, eps: float = 1e-7) -> torch.Tensor:
    """Muon-style fast Newton-Schulz orthogonalization for 2D matrix updates only."""
    if grad.ndim != 2:
        raise ValueError(f"Expected 2D matrix gradient, got shape {tuple(grad.shape)}")
    a, b, c = (3.4445, -4.7750, 2.0315)
    x = grad.float()
    transposed = x.size(0) > x.size(1)
    if transposed:
        x = x.t()
    x = x / (x.norm() + eps)
    for _ in range(max(1, int(steps))):
        gram = x @ x.t()
        x = a * x + (b * gram + c * (gram @ gram)) @ x
    return (x.t() if transposed else x).to(dtype=grad.dtype)
