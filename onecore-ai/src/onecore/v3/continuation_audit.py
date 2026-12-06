"""Non-zero-step V3 checkpoint continuation audit after the first bounded training segment."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import torch

from .checkpoint import load_v3_checkpoint, sha256_file
from .config import V3Config
from .scheduler import build_v3_scheduler


def _require_sha256(value: str, field: str) -> str:
    if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError(f"{field} must be a lowercase SHA-256")
    return value


def _optimizer_step_value(value: Any) -> float:
    if isinstance(value, torch.Tensor):
        if value.numel() != 1:
            raise ValueError("AdamW step counter must be a scalar")
        value = value.detach().cpu().item()
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError("AdamW step counter is invalid")
    return float(value)


def audit_first_five_update_checkpoint(
    *,
    checkpoint_path: str | Path,
    expected_checkpoint_sha256: str,
    expected_initialization_checkpoint_sha256: str,
    expected_candidate_weights_sha256: str,
    expected_training_request_sha256: str,
    expected_tokenizer_sha256: str,
    tokenizer_path: str | Path,
    training_result_path: str | Path,
    output_path: str | Path,
    config: V3Config | None = None,
) -> dict[str, Any]:
    """Restore the five-update checkpoint and require real AdamW/cursor/lineage progress."""
    expected_checkpoint_sha256 = _require_sha256(
        expected_checkpoint_sha256, "expected_checkpoint_sha256"
    )
    expected_initialization_checkpoint_sha256 = _require_sha256(
        expected_initialization_checkpoint_sha256, "expected_initialization_checkpoint_sha256"
    )
    expected_candidate_weights_sha256 = _require_sha256(
        expected_candidate_weights_sha256, "expected_candidate_weights_sha256"
    )
    expected_training_request_sha256 = _require_sha256(
        expected_training_request_sha256, "expected_training_request_sha256"
    )
    expected_tokenizer_sha256 = _require_sha256(
        expected_tokenizer_sha256, "expected_tokenizer_sha256"
    )
    checkpoint = Path(checkpoint_path).resolve()
    result_path = Path(training_result_path).resolve()
    if not checkpoint.is_file() or sha256_file(checkpoint) != expected_checkpoint_sha256:
        raise ValueError("trained V3 checkpoint is missing or its SHA-256 does not match")
    if not result_path.is_file():
        raise FileNotFoundError(f"V3 train_result.json not found: {result_path}")
    try:
        training = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"V3 training result is unreadable: {exc}") from exc
    if not isinstance(training, dict):
        raise ValueError("V3 training result must be a JSON object")

    config = config or V3Config()
    required_training = {
        "status": "completed_segment",
        "architecture_version": config.architecture_version,
        "optimizer": "AdamW",
        "initialization_kind": "donor_derived_calibrated_mlp",
        "global_step": 5,
        "optimizer_step": 5,
        "segment_start_step": 0,
        "segment_updates": 5,
        "optimizer_updates_total": 5,
        "owner_authorized_initial_updates": 5,
        "initialization_checkpoint_sha256": expected_initialization_checkpoint_sha256,
        "candidate_weights_sha256": expected_candidate_weights_sha256,
        "tokenizer_sha256": expected_tokenizer_sha256,
    }
    for field, expected in required_training.items():
        if training.get(field) != expected:
            raise ValueError(f"V3 training result has an invalid {field}: {training.get(field)!r}")
    if training.get("training_request_sha256") != expected_training_request_sha256:
        raise ValueError("V3 training result training-request SHA-256 mismatch")
    if training.get("checkpoint", {}).get("sha256") != expected_checkpoint_sha256:
        raise ValueError("V3 train_result checkpoint SHA-256 does not match the selected checkpoint")
    if type(training.get("optimizer_state_entries")) is not int or training["optimizer_state_entries"] < 1:
        raise ValueError("V3 training result reports no populated AdamW optimizer state")
    seed = training.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed != 20261124:
        raise ValueError("V3 first-segment seed does not match the canonical training request")
    if training.get("quality_certified") is not False:
        raise ValueError("first five-update training segment must not claim quality certification")

    if training.get("config_sha256") != config.fingerprint:
        raise ValueError("trained checkpoint is not bound to the requested V3 config")
    if config.is_canonical and training.get("architecture_version") != "onecore-v3-corrected-spec-3":
        raise ValueError("trained checkpoint is not bound to canonical corrected-spec-3")
    manifest_sha256 = _require_sha256(training.get("manifest_sha256"), "training manifest_sha256")
    train_manifest_sha256 = _require_sha256(
        training.get("train_manifest_sha256"), "training train_manifest_sha256"
    )
    tokenizer_file = Path(tokenizer_path).resolve()
    if not tokenizer_file.is_file():
        raise FileNotFoundError(f"adopted tokenizer file not found: {tokenizer_file}")
    tokenizer_digest = sha256_file(tokenizer_file)
    if tokenizer_digest != expected_tokenizer_sha256:
        raise ValueError("adopted tokenizer bytes do not match the pinned V3 tokenizer")
    if training.get("train_manifest_sha256") != train_manifest_sha256:
        raise ValueError("training train-manifest fingerprint is invalid")

    total_steps = training.get("total_steps")
    warmup_steps = training.get("warmup_steps")
    learning_rate = training.get("learning_rate_base")
    weight_decay = training.get("weight_decay")
    if (
        isinstance(total_steps, bool) or not isinstance(total_steps, int) or total_steps != 20000
        or isinstance(warmup_steps, bool) or not isinstance(warmup_steps, int) or warmup_steps != 200
        or isinstance(learning_rate, bool) or not isinstance(learning_rate, (int, float)) or learning_rate != 3e-4
        or isinstance(weight_decay, bool) or not isinstance(weight_decay, (int, float)) or weight_decay != 0.1
        or training.get("optimizer_betas") != [0.9, 0.95]
    ):
        raise ValueError("five-update checkpoint training schedule or AdamW hyperparameters changed")

    torch.set_num_threads(4)
    try:
        torch.set_num_interop_threads(1)
    except RuntimeError:
        pass
    torch.manual_seed(seed)
    model = config.build_model().cpu()
    optimizer = torch.optim.AdamW(
        model.parameters(),
        lr=float(learning_rate),
        betas=(0.9, 0.95),
        eps=1e-8,
        weight_decay=float(weight_decay),
    )
    scheduler = build_v3_scheduler(optimizer, warmup_steps=warmup_steps, total_steps=total_steps)
    step, payload = load_v3_checkpoint(
        checkpoint,
        model,
        optimizer,
        scheduler,
        config,
        expected_manifest_sha256=manifest_sha256,
        expected_parent_checkpoint_sha256=expected_initialization_checkpoint_sha256,
        expected_tokenizer_sha256=expected_tokenizer_sha256,
        map_location="cpu",
    )
    if step != 5:
        raise ValueError(f"V3 continuation checkpoint must restore at global_step=5, got {step}")
    if not optimizer.state:
        raise ValueError("five-update checkpoint has no populated AdamW optimizer state")
    if scheduler.last_epoch != 5:
        raise ValueError("V3 scheduler did not advance exactly five steps")

    state_steps: list[float] = []
    for parameter, state in optimizer.state.items():
        if not isinstance(parameter, torch.nn.Parameter) or not isinstance(state, dict):
            raise ValueError("V3 checkpoint contains an invalid AdamW parameter state")
        if not {"step", "exp_avg", "exp_avg_sq"}.issubset(state):
            raise ValueError("AdamW state is missing step/exp_avg/exp_avg_sq")
        current_step = _optimizer_step_value(state["step"])
        if current_step < 1:
            raise ValueError("AdamW state counter did not advance")
        state_steps.append(current_step)
        for name in ("exp_avg", "exp_avg_sq"):
            tensor = state[name]
            if not isinstance(tensor, torch.Tensor) or tensor.shape != parameter.shape:
                raise ValueError(f"AdamW {name} tensor shape does not match its model parameter")
            if not torch.isfinite(tensor).all().item():
                raise ValueError(f"AdamW {name} contains non-finite values")
    if max(state_steps) < 5:
        raise ValueError("no AdamW parameter state records all five optimizer updates")

    data_state = payload.get("data_state")
    if data_state != training.get("data_state"):
        raise ValueError("trained checkpoint data cursors differ from train_result.json")
    families = data_state.get("families") if isinstance(data_state, dict) else None
    expected_families = {"text", "tool", "image", "audio", "video"}
    if not isinstance(families, dict) or set(families) != expected_families:
        raise ValueError("continuation checkpoint does not contain all five family cursors")
    for family, cursor in families.items():
        if not isinstance(cursor, dict) or type(cursor.get("rows_consumed")) is not int or cursor["rows_consumed"] < 5:
            raise ValueError(f"V3 family cursor did not advance through five joint updates: {family}")
    source_cursors = data_state.get("source_cursors")
    if not isinstance(source_cursors, dict) or not source_cursors:
        raise ValueError("continuation checkpoint is missing source cursors")
    if config.is_canonical and len(source_cursors) != 22:
        raise ValueError("continuation checkpoint source cursor count differs from the pinned V3 corpus")
    if any(
        not isinstance(cursor, dict) or type(cursor.get("rows_consumed")) is not int or cursor["rows_consumed"] < 5
        for cursor in source_cursors.values()
    ):
        raise ValueError("one or more external V3 source cursors did not advance through the first five updates")

    lineage = payload.get("lineage")
    if not isinstance(lineage, dict):
        raise ValueError("non-zero-step checkpoint is missing lineage")
    if lineage.get("parent_checkpoint_sha256") != expected_initialization_checkpoint_sha256:
        raise ValueError("first trained checkpoint does not descend from the audited donor initialization")
    if (
        lineage.get("initialization_seed") != seed
        or lineage.get("training_request_sha256") != expected_training_request_sha256
        or lineage.get("initialization_checkpoint_sha256") != expected_initialization_checkpoint_sha256
        or lineage.get("candidate_weights_sha256") != expected_candidate_weights_sha256
        or lineage.get("owner_authorized_initial_updates") != 5
    ):
        raise ValueError("first trained checkpoint did not preserve complete initialization lineage")
    initialization = lineage.get("initialization")
    if (
        not isinstance(initialization, dict)
        or initialization.get("kind") != "donor_derived_calibrated_mlp"
        or initialization.get("candidate_sha256") != expected_candidate_weights_sha256
        or initialization.get("approved_for_training") is not False
        or initialization.get("whole_model_quality_certified") is not False
    ):
        raise ValueError("first trained checkpoint lost or altered the original donor provenance")

    result = {
        "status": "passed",
        "audit_kind": "real_v3_nonzero_step_adamw_cursor_rng_continuation",
        "architecture_version": config.architecture_version,
        "config_sha256": config.fingerprint,
        "manifest_sha256": manifest_sha256,
        "train_manifest_sha256": train_manifest_sha256,
        "tokenizer_sha256": tokenizer_digest,
        "checkpoint_sha256": expected_checkpoint_sha256,
        "checkpoint_bytes": checkpoint.stat().st_size,
        "global_step": step,
        "optimizer_updates": 5,
        "optimizer_state_entries": len(optimizer.state),
        "adamw_state_step_min": min(state_steps),
        "adamw_state_step_max": max(state_steps),
        "scheduler_type": type(scheduler).__name__,
        "scheduler_last_epoch": int(scheduler.last_epoch),
        "family_cursors": families,
        "source_cursor_count": len(source_cursors),
        "initialization_checkpoint_sha256": expected_initialization_checkpoint_sha256,
        "candidate_weights_sha256": expected_candidate_weights_sha256,
        "initialization_seed": seed,
        "training_request_sha256": expected_training_request_sha256,
        "parent_checkpoint_sha256": lineage["parent_checkpoint_sha256"],
        "initialization_kind": initialization["kind"],
        "quality_certified": False,
        "optimizer_step_executed_by_auditor": False,
        "checkpoint_loaded_and_validated": True,
        "rng_state_restored": True,
    }
    destination = Path(output_path).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.partial")
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(destination)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit the first non-zero OneCore V3 optimizer checkpoint without further updates.")
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--checkpoint-sha256", required=True)
    parser.add_argument("--initialization-checkpoint-sha256", required=True)
    parser.add_argument("--candidate-weights-sha256", required=True)
    parser.add_argument("--training-request-sha256", required=True)
    parser.add_argument("--tokenizer-sha256", required=True)
    parser.add_argument("--tokenizer", required=True)
    parser.add_argument("--train-result", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    result = audit_first_five_update_checkpoint(
        checkpoint_path=args.checkpoint,
        expected_checkpoint_sha256=args.checkpoint_sha256,
        expected_initialization_checkpoint_sha256=args.initialization_checkpoint_sha256,
        expected_candidate_weights_sha256=args.candidate_weights_sha256,
        expected_training_request_sha256=args.training_request_sha256,
        expected_tokenizer_sha256=args.tokenizer_sha256,
        tokenizer_path=args.tokenizer,
        training_result_path=args.train_result,
        output_path=args.output,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
