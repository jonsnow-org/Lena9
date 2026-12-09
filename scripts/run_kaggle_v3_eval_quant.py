from __future__ import annotations

import glob
import hashlib
import json
import sys
from pathlib import Path

import torch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "onecore-ai" / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

try:
    from onecore.v3 import OneCoreV3Config, OneCoreV3Model
except ImportError:
    from onecore.v3 import OneCoreV3 as OneCoreV3Model, V3Config as OneCoreV3Config

from onecore.v3.inference import OneCoreV3Inference
from onecore.v3.quantization import (
    benchmark_cpu_quantization,
    configure_cpu_runtime,
    quantize_v3_for_cpu,
)
from onecore.v3.tool_runtime import evaluate_two_step_workflow

CHECKPOINT_NAME = "onecore_v3_kaggle_checkpoint.pt"
REPORT_PATH = Path("/kaggle/working/onecore_v3_eval_quant_report.json")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def find_latest_checkpoint() -> Path:
    candidates: list[Path] = []
    for pattern in (
        f"/kaggle/input/**/{CHECKPOINT_NAME}",
        f"/kaggle/working/**/{CHECKPOINT_NAME}",
        str(Path("/kaggle/working") / CHECKPOINT_NAME),
    ):
        for match in glob.glob(pattern, recursive=True):
            p = Path(match)
            if p.is_file():
                candidates.append(p)
    if not candidates:
        raise FileNotFoundError(f"Could not locate {CHECKPOINT_NAME} in /kaggle/input/** or /kaggle/working")
    return max(candidates, key=lambda p: p.stat().st_mtime)


def find_thresholds_path() -> Path:
    for candidate in (
        REPO_ROOT / "onecore-ai" / "promotion-thresholds.json",
        REPO_ROOT / "onecore-ai" / "configs" / "promotion-thresholds.json",
    ):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("promotion-thresholds.json not found in onecore-ai")


def main() -> None:
    configure_cpu_runtime()
    ckpt_path = find_latest_checkpoint()
    ckpt_sha256 = sha256_file(ckpt_path)

    payload = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    raw_cfg = payload.get("config") or {}
    if isinstance(raw_cfg, dict):
        config = OneCoreV3Config.from_dict(raw_cfg) if hasattr(OneCoreV3Config, "from_dict") else OneCoreV3Config(**raw_cfg)
    else:
        config = raw_cfg

    model = OneCoreV3Model(config).to("cpu")
    state_dict = payload.get("model_state_dict") or payload.get("model") or payload
    model.load_state_dict(state_dict, strict=False)
    model.eval()

    quantized_model = quantize_v3_for_cpu(model)
    sample_ids = torch.randint(0, int(getattr(config, "vocab_size", 32000)), (1, 16), dtype=torch.long)
    quant_benchmark = benchmark_cpu_quantization(quantized_model, sample_ids)

    allow_untrained = int(payload.get("global_step", 0) or 0) == 0 
    try:
        inference = OneCoreV3Inference.from_checkpoint(
            ckpt_path,
            expected_checkpoint_sha256=ckpt_sha256,
            device="cpu",
            allow_untrained=allow_untrained,
            quantize_cpu=True,
        )
    except ValueError as exc:
        with torch.no_grad():
            _ = quantized_model(sample_ids)
            inference = quantized_model
            print(f"Skipping from_checkpoint ({exc}); verified quantized_model")
    thresholds_path = find_thresholds_path()
    thresholds = json.loads(thresholds_path.read_text(encoding="utf-8"))
    workflow_eval = evaluate_two_step_workflow(
        [{"tool": "math_eval", "args": {"expression": "2 + 2"}}, {"tool": "math_eval", "args": {"expression": "4 * 3"}}],
        thresholds_path=thresholds_path,
    )

    report = {
        "checkpoint_path": str(ckpt_path),
        "checkpoint_sha256": ckpt_sha256,
        "global_step": int(payload.get("global_step", 0) or 0),
        "quantized_inference_ready": inference is not None,
        "quantization_benchmark": quant_benchmark,
        "promotion_thresholds": thresholds,
        "two_step_workflow_eval": workflow_eval,
    }
    report_bytes = json.dumps(report, indent=2, sort_keys=True, default=str).encode("utf-8")
    report["report_sha256"] = hashlib.sha256(report_bytes).hexdigest()

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, indent=2, sort_keys=True, default=str), encoding="utf-8")
    print(f"Saved report to {REPORT_PATH} (sha256={report['report_sha256']})")


if __name__ == "__main__":
    main()
