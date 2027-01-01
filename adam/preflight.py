"""Read-only preflight readiness audit for Adam before training.

Inspects manifest.json, tokenizer.json, estimated memory footprint, and CUDA
availability, and writes a JSON report without building an optimizer or
starting training.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from adam import AdamConfig, AdamTokenizer
from training import AdamManifest

CANONICAL_PARAM_COUNT = 307_585_856


def _estimate_memory(param_count: int, batch_size: int, seq_len: int, width: int, layers: int) -> dict[str, float]:
    bytes_per_param = {
        "fp32_weights": 4,
        "bf16_weights": 2,
        "fp32_grads": 4,
        "adamw_optimizer_states_fp32": 8,
    }
    gb = 1024 ** 3
    estimates = {name: round((param_count * b) / gb, 3) for name, b in bytes_per_param.items()}
    activation_bytes = batch_size * seq_len * width * max(layers, 1) * 2 * 4
    estimates["estimated_activations_gb"] = round(activation_bytes / gb, 3)
    estimates["total_training_estimate_gb"] = round(
        estimates["fp32_weights"]
        + estimates["fp32_grads"]
        + estimates["adamw_optimizer_states_fp32"]
        + estimates["estimated_activations_gb"],
        3,
    )
    return estimates


def _inspect_cuda() -> dict[str, Any]:
    try:
        import torch
    except Exception as exc:
        return {"torch_available": False, "cuda_available": False, "error": str(exc)}

    info: dict[str, Any] = {
        "torch_available": True,
        "torch_version": torch.__version__,
        "cuda_available": bool(torch.cuda.is_available()),
        "device_count": 0,
        "devices": [],
    }
    if info["cuda_available"]:
        count = int(torch.cuda.device_count())
        info["device_count"] = count
        for idx in range(count):
            props = torch.cuda.get_device_properties(idx)
            info["devices"].append({
                "index": idx,
                "name": props.name,
                "total_memory_gb": round(props.total_memory / (1024 ** 3), 3),
                "capability": f"{props.major}.{props.minor}",
            })
    return info


def _inspect_manifest(path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {"path": str(path), "exists": path.exists(), "valid": False}
    if not path.exists():
        result["error"] = "manifest.json not found"
        return result
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        manifest = AdamManifest.from_file(path) if hasattr(AdamManifest, "from_file") else AdamManifest(path)
        result["valid"] = True
        result["schema_version"] = raw.get("schema_version")
        result["data_ownership"] = raw.get("data_ownership")
        result["splits"] = sorted(raw.get("splits", {}).keys()) if isinstance(raw.get("splits"), dict) else []
        result["manifest_type"] = type(manifest).__name__
    except Exception as exc:
        result["error"] = str(exc)
    return result


def _inspect_tokenizer(path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {"path": str(path), "exists": path.exists(), "valid": False}
    if not path.exists():
        result["error"] = "tokenizer.json not found"
        return result
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        tokenizer = AdamTokenizer.from_file(path) if hasattr(AdamTokenizer, "from_file") else AdamTokenizer(path)
        result["valid"] = True
        vocab = raw.get("model", {}).get("vocab", {}) if isinstance(raw, dict) else {}
        result["vocab_size"] = len(vocab) if isinstance(vocab, dict) else None
        result["tokenizer_type"] = type(tokenizer).__name__
    except Exception as exc:
        result["error"] = str(exc)
    return result


def run_preflight(
    manifest_path: Path,
    tokenizer_path: Path,
    output_path: Path,
    batch_size: int = 1,
    seq_len: int = 4096,
) -> dict[str, Any]:
    cfg = AdamConfig()
    width = cfg.dim
    layers = cfg.layers
    analytic_params = cfg.calculate_params()["total"]
    param_count = analytic_params if analytic_params == CANONICAL_PARAM_COUNT else analytic_params
    report: dict[str, Any] = {
        "read_only": True,
        "optimizer_built": False,
        "training_started": False,
        "config": {
            "width": width,
            "layers": layers,
            "batch_size": batch_size,
            "seq_len": seq_len,
            "canonical_param_count": CANONICAL_PARAM_COUNT,
            "analytic_param_count": analytic_params,
            "matches_canonical_param_count": analytic_params == CANONICAL_PARAM_COUNT,
        },
        "manifest": _inspect_manifest(manifest_path),
        "tokenizer": _inspect_tokenizer(tokenizer_path),
        "memory_estimate_gb": _estimate_memory(param_count, batch_size, seq_len, width, layers),
        "cuda": _inspect_cuda(),
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only preflight audit for Adam pretraining.")
    parser.add_argument("--manifest", type=Path, default=Path("manifest.json"), help="Path to manifest.json")
    parser.add_argument("--tokenizer", type=Path, default=Path("tokenizer.json"), help="Path to tokenizer.json")
    parser.add_argument("--output", type=Path, default=Path("preflight_report.json"), help="Output JSON report path")
    parser.add_argument("--batch-size", type=int, default=1, help="Batch size for memory estimate")
    parser.add_argument("--seq-len", type=int, default=4096, help="Sequence length for memory estimate")
    args = parser.parse_args()

    report = run_preflight(args.manifest, args.tokenizer, args.output, args.batch_size, args.seq_len)
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
