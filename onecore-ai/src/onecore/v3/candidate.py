"""Validated serialization for an experimental donor-derived OneCore V3 MLP initialization.

This format carries explicit donor provenance and is not a trained/approved checkpoint.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping

import torch

FORMAT_VERSION = 1
CANDIDATE_KIND = "onecore-v3-donor-derived-mlp-initialization"
PINNED_DONOR_REPO_ID = "Qwen/Qwen3-0.6B-Base"
PINNED_DONOR_REVISION = "da87bfb608c14b7cf20ba1ce41287e8de496c0cd"
PINNED_DONOR_WEIGHT_SHA256 = "cd2a512003e2f9f3cd3c32a9c3573f820bb28c940f73c57b1ddaa983d9223eba"
PINNED_DONOR_LAYERS = (3, 10, 17, 24)
PINNED_PROBE_REPO_ID = "HuggingFaceFW/fineweb-2"
PINNED_PROBE_CONFIG = "arb_Arab"
PINNED_PROBE_SPLIT = "train"


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _require_sha256(value: str, field: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(char not in "0123456789abcdef" for char in value)
    ):
        raise ValueError(f"{field} must be a lowercase SHA-256 digest")
    return value


def _tensor_digest(value: torch.Tensor) -> str:
    tensor = value.detach().to(device="cpu", dtype=torch.float32).contiguous()
    return hashlib.sha256(tensor.numpy().tobytes()).hexdigest()


def _normalize_weights(
    weights: Mapping[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]],
    config: Any,
) -> tuple[dict[str, dict[str, torch.Tensor]], dict[str, dict[str, str]]]:
    expected_blocks = set(range(config.unique_blocks))
    if set(weights) != expected_blocks:
        raise ValueError("candidate must provide all and only the unique OneCore MLP blocks")
    expected_shapes = (
        (config.hidden_size, config.width),
        (config.hidden_size, config.width),
        (config.width, config.hidden_size),
    )
    result: dict[str, dict[str, torch.Tensor]] = {}
    hashes: dict[str, dict[str, str]] = {}
    for block in range(config.unique_blocks):
        values = weights[block]
        if not isinstance(values, (tuple, list)) or len(values) != 3:
            raise ValueError(f"block {block} must contain gate, up and down projections")
        local: dict[str, torch.Tensor] = {}
        local_hashes: dict[str, str] = {}
        for name, value, shape in zip(("gate", "up", "down"), values, expected_shapes, strict=True):
            if not isinstance(value, torch.Tensor):
                raise TypeError(f"block {block} {name} must be a tensor")
            tensor = value.detach().to(device="cpu", dtype=torch.float32).contiguous()
            if tuple(tensor.shape) != shape or not torch.isfinite(tensor).all().item():
                raise ValueError(f"block {block} {name} has invalid shape or non-finite values")
            local[name] = tensor
            local_hashes[name] = _tensor_digest(tensor)
        result[str(block)] = local
        hashes[str(block)] = local_hashes
    return result, hashes



def _candidate_probe_document_counts(
    calibration: Mapping[str, Any], heldout: Mapping[str, Any]
) -> dict[str, int]:
    values = {
        "calibration_documents": calibration.get("documents", 0),
        "selection_documents": calibration.get("selection_documents", 0),
        "heldout_documents": heldout.get("documents", 0),
    }
    for name, value in values.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")
    if values["calibration_documents"] < 1 or values["heldout_documents"] < 1:
        raise ValueError("candidate probe must contain fit and held-out documents")
    return {"documents_total": sum(values.values()), **values}


def save_calibrated_mlp_candidate(
    output_path: str | Path,
    *,
    weights: Mapping[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]],
    config: Any,
    tokenizer_sha256: str,
    donor_repo_id: str,
    donor_revision: str,
    donor_weight_sha256: str,
    donor_layers: tuple[int, ...],
    probe_repo_id: str,
    probe_config: str,
    probe_split: str,
    probe_revision: str,
    probe_document_set_sha256: str,
    run_id: str,
    method: str,
    calibration: Mapping[str, Any],
    heldout: Mapping[str, Any],
    evaluation: Mapping[str, Any],
) -> dict[str, Any]:
    if not getattr(config, "is_canonical", False):
        raise ValueError("candidate export requires canonical corrected-spec-3")
    tokenizer_sha256 = _require_sha256(tokenizer_sha256, "tokenizer_sha256")
    donor_weight_sha256 = _require_sha256(donor_weight_sha256, "donor_weight_sha256")
    probe_document_set_sha256 = _require_sha256(probe_document_set_sha256, "probe_document_set_sha256")
    if not run_id or not str(run_id).strip():
        raise ValueError("candidate run_id must be non-empty")
    if (
        donor_repo_id != PINNED_DONOR_REPO_ID
        or donor_revision != PINNED_DONOR_REVISION
        or donor_weight_sha256 != PINNED_DONOR_WEIGHT_SHA256
        or tuple(donor_layers) != PINNED_DONOR_LAYERS
    ):
        raise ValueError("candidate donor lineage does not match the pinned Qwen3 source")
    if (
        probe_repo_id != PINNED_PROBE_REPO_ID
        or probe_config != PINNED_PROBE_CONFIG
        or probe_split != PINNED_PROBE_SPLIT
        or not isinstance(probe_revision, str)
        or len(probe_revision) != 40
        or any(char not in "0123456789abcdef" for char in probe_revision)
    ):
        raise ValueError("candidate probe lineage does not match the pinned Arabic TRAIN source")
    if not method or not donor_repo_id or not donor_revision or not probe_repo_id:
        raise ValueError("candidate donor/probe/method provenance is incomplete")
    if evaluation.get("preliminary_graft_screen_passed") is not True:
        raise ValueError("candidate export is blocked because the preliminary graft screen failed")
    if evaluation.get("whole_model_quality_gate_passed") is not False:
        raise ValueError("candidate must not claim a whole-model quality certification")
    if calibration.get("heldout_documents_used_for_scale_fit") is not False:
        raise ValueError("held-out documents must never be used to fit calibration scales")
    if heldout.get("used_for_scale_fit") is not False:
        raise ValueError("held-out evaluation data must remain separate from calibration")
    scales = calibration.get("per_block")
    if not isinstance(scales, Mapping) or set(scales) != {str(i) for i in range(config.unique_blocks)}:
        raise ValueError("candidate calibration must provide one scale record per unique block")
    for block, record in scales.items():
        scale = float(record.get("down_projection_scale", float("nan")))
        if not math.isfinite(scale) or not 0.01 <= scale <= 10.0:
            raise ValueError(f"candidate block {block} has an invalid calibration scale")

    normalized, tensor_hashes = _normalize_weights(weights, config)
    payload = {
        "format_version": FORMAT_VERSION,
        "kind": CANDIDATE_KIND,
        "metadata": {
            "architecture_family": "onecore-v3",
            "architecture_version": config.architecture_version,
            "config_sha256": config.fingerprint,
            "tokenizer_sha256": tokenizer_sha256,
            "run_id": str(run_id),
            "method": method,
            "donor": {
                "repo_id": donor_repo_id,
                "revision": donor_revision,
                "weight_sha256": donor_weight_sha256,
                "selected_layers": list(donor_layers),
                "weight_scope": "SwiGLU gate_proj/up_proj/down_proj only",
            },
            "probe": {
                "repo_id": probe_repo_id,
                "config": probe_config,
                "split": probe_split,
                "revision": probe_revision,
                "ordered_document_set_sha256": probe_document_set_sha256,
                **_candidate_probe_document_counts(calibration, heldout),
                "raw_text_saved": False,
            },
            "calibration": dict(calibration),
            "heldout_evaluation": dict(heldout),
            "evaluation": dict(evaluation),
            "tensor_sha256": tensor_hashes,
            "trainable_parameter_count_unchanged": True,
            "optimizer_updates": 0,
            "global_step": 0,
            "whole_model_quality_certified": False,
            "approved_for_production": False,
            "approved_for_training": False,
            "commercial_data_rights_certified": False,
        },
        "weights": normalized,
    }
    # Ensure all provenance is serializable before writing a binary artifact.
    json.dumps(payload["metadata"], sort_keys=True, allow_nan=False)
    target = Path(output_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(f"refusing to overwrite donor candidate: {target}")
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".partial", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            torch.save(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return {
        "path": str(target),
        "sha256": sha256_file(target),
        "bytes": target.stat().st_size,
        "tensor_sha256": tensor_hashes,
        "exported": True,
        "quality_certified": False,
        "approved_for_training": False,
    }


def load_calibrated_mlp_candidate(
    candidate_path: str | Path,
    *,
    expected_candidate_sha256: str,
    config: Any,
    expected_tokenizer_sha256: str,
) -> tuple[dict[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]], dict[str, Any]]:
    expected_candidate_sha256 = _require_sha256(expected_candidate_sha256, "expected_candidate_sha256")
    expected_tokenizer_sha256 = _require_sha256(expected_tokenizer_sha256, "expected_tokenizer_sha256")
    path = Path(candidate_path).resolve()
    if not path.is_file() or sha256_file(path) != expected_candidate_sha256:
        raise ValueError("candidate file is missing or its SHA-256 does not match")
    payload = torch.load(path, map_location="cpu", weights_only=True)
    if not isinstance(payload, dict) or payload.get("format_version") != FORMAT_VERSION or payload.get("kind") != CANDIDATE_KIND:
        raise ValueError("unsupported OneCore donor candidate artifact format")
    metadata = payload.get("metadata")
    raw_weights = payload.get("weights")
    if not isinstance(metadata, dict) or not isinstance(raw_weights, dict):
        raise ValueError("candidate artifact is missing metadata or weights")
    if metadata.get("architecture_family") != "onecore-v3" or metadata.get("architecture_version") != config.architecture_version:
        raise ValueError("candidate architecture identity mismatch")
    if metadata.get("config_sha256") != config.fingerprint:
        raise ValueError("candidate config fingerprint mismatch")
    if metadata.get("tokenizer_sha256") != expected_tokenizer_sha256:
        raise ValueError("candidate tokenizer fingerprint mismatch")
    if metadata.get("whole_model_quality_certified") is not False or metadata.get("approved_for_production") is not False:
        raise ValueError("candidate incorrectly claims quality certification or production approval")
    if metadata.get("approved_for_training") is not False or metadata.get("optimizer_updates") != 0 or metadata.get("global_step") != 0:
        raise ValueError("candidate provenance indicates unauthorized training or promotion")
    if metadata.get("evaluation", {}).get("preliminary_graft_screen_passed") is not True:
        raise ValueError("candidate did not pass its recorded preliminary held-out screen")
    tensor_records = metadata.get("tensor_sha256")
    if not isinstance(tensor_records, dict):
        raise ValueError("candidate artifact has no per-tensor SHA-256 map")
    expected_shapes = (
        (config.hidden_size, config.width),
        (config.hidden_size, config.width),
        (config.width, config.hidden_size),
    )
    result: dict[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]] = {}
    for block in range(config.unique_blocks):
        key = str(block)
        record = raw_weights.get(key)
        hashes = tensor_records.get(key)
        if not isinstance(record, dict) or not isinstance(hashes, dict):
            raise ValueError(f"candidate artifact is missing block {block}")
        local = []
        for name, shape in zip(("gate", "up", "down"), expected_shapes, strict=True):
            value = record.get(name)
            if not isinstance(value, torch.Tensor):
                raise ValueError(f"candidate block {block} {name} is not a tensor")
            tensor = value.detach().to(device="cpu", dtype=torch.float32).contiguous()
            if tuple(tensor.shape) != shape or not torch.isfinite(tensor).all().item():
                raise ValueError(f"candidate block {block} {name} has invalid shape or values")
            if _tensor_digest(tensor) != hashes.get(name):
                raise ValueError(f"candidate block {block} {name} SHA-256 mismatch")
            local.append(tensor)
        result[block] = (local[0], local[1], local[2])
    if set(raw_weights) != {str(i) for i in range(config.unique_blocks)}:
        raise ValueError("candidate has unknown or duplicate MLP blocks")
    donor = metadata.get("donor", {})
    if not isinstance(donor, dict):
        raise ValueError("candidate donor lineage is incomplete")
    if (
        donor.get("repo_id") != PINNED_DONOR_REPO_ID
        or donor.get("revision") != PINNED_DONOR_REVISION
        or donor.get("weight_sha256") != PINNED_DONOR_WEIGHT_SHA256
        or donor.get("selected_layers") != list(PINNED_DONOR_LAYERS)
    ):
        raise ValueError("candidate donor lineage does not match the pinned Qwen3 source")
    _require_sha256(donor.get("weight_sha256"), "metadata.donor.weight_sha256")
    probe = metadata.get("probe", {})
    if (
        not isinstance(probe, dict)
        or probe.get("repo_id") != PINNED_PROBE_REPO_ID
        or probe.get("config") != PINNED_PROBE_CONFIG
        or probe.get("split") != PINNED_PROBE_SPLIT
        or not isinstance(probe.get("revision"), str)
        or len(probe.get("revision")) != 40
        or any(char not in "0123456789abcdef" for char in probe.get("revision"))
    ):
        raise ValueError("candidate probe lineage does not match the pinned Arabic TRAIN source")
    calibration = metadata.get("calibration", {})
    heldout = metadata.get("heldout_evaluation", {})
    expected_probe_documents = (
        int(calibration.get("documents", -1))
        + int(calibration.get("selection_documents", 0))
        + int(heldout.get("documents", -1))
    )
    if (
        probe.get("documents_total") != expected_probe_documents
        or probe.get("selection_documents", 0) != int(calibration.get("selection_documents", 0))
    ):
        raise ValueError("candidate probe document counts do not match fit/selection/held-out splits")
    evaluation = metadata.get("evaluation", {})
    if (
        not isinstance(calibration, dict)
        or calibration.get("heldout_documents_used_for_scale_fit") is not False
        or not isinstance(heldout, dict)
        or heldout.get("used_for_scale_fit") is not False
        or not isinstance(evaluation, dict)
        or evaluation.get("preliminary_graft_screen_passed") is not True
        or evaluation.get("finite_and_bounded_activation_screen_passed") is not True
        or evaluation.get("five_percent_nll_non_degradation_screen_passed") is not True
    ):
        raise ValueError("candidate does not contain a valid held-out calibration and screen report")
    return result, metadata


@torch.no_grad()
def apply_calibrated_mlp_candidate(
    model: Any,
    weights: Mapping[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]],
) -> dict[str, Any]:
    config = getattr(model, "cfg", None)
    if config is None or len(getattr(model, "blocks", ())) != config.unique_blocks:
        raise ValueError("candidate target is not a compatible OneCore model")
    normalized, hashes = _normalize_weights(weights, config)
    before = int(model.count_parameters())
    for block in range(config.unique_blocks):
        module = model.blocks[block].mlp
        local = normalized[str(block)]
        module.gate.weight.copy_(local["gate"].to(dtype=module.gate.weight.dtype))
        module.up.weight.copy_(local["up"].to(dtype=module.up.weight.dtype))
        module.down.weight.copy_(local["down"].to(dtype=module.down.weight.dtype))
    after = int(model.count_parameters())
    if before != after:
        raise RuntimeError("candidate installation unexpectedly changed parameter count")
    return {
        "unique_blocks": config.unique_blocks,
        "parameters_before": before,
        "parameters_after": after,
        "parameter_count_unchanged": True,
        "tensor_sha256": hashes,
    }
