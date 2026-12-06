"""Canonical OneCore V3 warmup/cosine learning-rate schedule.

The training runner and checkpoint audit must use the same builder so a
checkpoint can always be restored under the exact scheduler that produced it.
"""
from __future__ import annotations

import math

from torch.optim import Optimizer
from torch.optim.lr_scheduler import LambdaLR


def learning_rate_multiplier(step: int, *, warmup_steps: int, total_steps: int) -> float:
    if isinstance(step, bool) or not isinstance(step, int) or step < 0:
        raise ValueError("step must be a non-negative integer")
    if isinstance(warmup_steps, bool) or not isinstance(warmup_steps, int) or warmup_steps < 0:
        raise ValueError("warmup_steps must be a non-negative integer")
    if isinstance(total_steps, bool) or not isinstance(total_steps, int) or total_steps <= warmup_steps:
        raise ValueError("total_steps must be greater than warmup_steps")
    if warmup_steps and step < warmup_steps:
        return max(1, step + 1) / warmup_steps
    progress = (step - warmup_steps) / (total_steps - warmup_steps)
    progress = min(1.0, max(0.0, progress))
    return 0.1 + 0.9 * 0.5 * (1.0 + math.cos(math.pi * progress))


def build_v3_scheduler(
    optimizer: Optimizer,
    *,
    warmup_steps: int,
    total_steps: int,
) -> LambdaLR:
    if not isinstance(optimizer, Optimizer):
        raise TypeError("optimizer must be a torch Optimizer")
    # Validate the schedule before constructing LambdaLR (which evaluates step 0).
    learning_rate_multiplier(0, warmup_steps=warmup_steps, total_steps=total_steps)
    return LambdaLR(
        optimizer,
        lr_lambda=lambda step: learning_rate_multiplier(
            step, warmup_steps=warmup_steps, total_steps=total_steps
        ),
    )
