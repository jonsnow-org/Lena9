from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "onecore-ai" / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

import torch

from onecore.v3.evaluation_contract import (
    audit_eval_isolation,
    verify_checkpoint_provenance,
)
from onecore.v3.sigreg import compute_latent_isotropy_diagnostics

GOLDEN_EVAL_PROMPTS = [
    "Calculate 19 * 23 + 7 using math_eval.",
    "اشرح باختصار كيف يعمل نموذج OneCore V3.",
    "Extract key=value from JSON {\"status\": \"ok\", \"step\": 38688}.",
]


def build_curated_samples() -> list[dict[str, str]]:
    return [
        {
            "family": "tool",
            "lang": "ar",
            "prompt": "User: احسب ناتج (145 * 12) + 36 باستخدام أداة math_eval وتحقق من النتيجة.\nAssistant:",
            "target": "Thought: سأستخدم أداة math_eval لحساب التعبير بدقة.\nAction: math_eval {\"expression\": \"(145 * 12) + 36\"}\nObservation: {\"ok\": true, \"result\": 1776}\nFinal: النتيجة هي 1776.",
        },
        {
            "family": "tool",
            "lang": "en",
            "prompt": "User: Look up memory key project_goal, and if missing, save a fallback note.\nAssistant:",
            "target": "Thought: First check knowledge_recall for project_goal.\nAction: knowledge_recall {\"key\": \"project_goal\"}\nObservation: {\"ok\": false, \"error\": \"not_found\"}\nThought: The key is missing, so recover by saving the default goal.\nAction: knowledge_save {\"key\": \"project_goal\", \"value\": \"OneCore V3 60k\"}\nObservation: {\"ok\": true}\nFinal: Key was missing, so I saved project_goal as OneCore V3 60k.",
        },
        {
            "family": "text",
            "lang": "ar",
            "prompt": "User: لماذا نستخدم التكميم (Quantization) بعد التدريب على المعالج؟\nAssistant:",
            "target": "يقلل التكميم حجم الأوزان ويسرّع الاستدلال على المعالج المركزي (CPU) مع الحفاظ على دقة قريبة من الدقة الكاملة FP32.",
        },
        {
            "family": "text",
            "lang": "en",
            "prompt": "User: Debug this Python error: KeyError: 'global_step' when reading a partial checkpoint.\nAssistant:",
            "target": "Use payload.get('global_step', 0) instead of direct indexing payload['global_step'], and validate the checkpoint schema before loading.",
        },
    ]


def find_checkpoint() -> Path | None:
    candidates = [
        Path("/kaggle/input/onecore-v3-training/onecore_v3_kaggle_checkpoint.pt"),
        Path("/kaggle/working/onecore_v3_kaggle_checkpoint.pt"),
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def main() -> None:
    start = time.time()
    out_dir = Path("/kaggle/working") if Path("/kaggle/working").exists() else Path(".")
    curated = build_curated_samples()

    isolation = audit_eval_isolation(
        [item["prompt"] for item in curated],
        GOLDEN_EVAL_PROMPTS,
    )

    curated_path = out_dir / "curated_onecore_v3_pack.jsonl"
    with curated_path.open("w", encoding="utf-8") as handle:
        for row in curated:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    ckpt_path = find_checkpoint()
    provenance_dict: dict[str, object] = {"verified": False, "reason": "not_found"}
    latent_diag: dict[str, float] = {}

    if ckpt_path is not None:
        prov = verify_checkpoint_provenance(ckpt_path)
        provenance_dict = {
            "path": prov.path,
            "sha256": prov.sha256,
            "size_bytes": prov.size_bytes,
            "verified": prov.verified,
            "reason": prov.reason,
        }
        try:
            payload = torch.load(ckpt_path, map_location="cpu", weights_only=False)
            state = payload.get("model_state_dict", payload) if isinstance(payload, dict) else {}
            if isinstance(state, dict):
                for key, tensor in state.items():
                    if isinstance(tensor, torch.Tensor) and tensor.ndim == 2 and tensor.shape[0] >= 32 and "embed" in key.lower():
                        sample = tensor[: min(256, tensor.shape[0])]
                        latent_diag = compute_latent_isotropy_diagnostics(sample, num_projections=128)
                        provenance_dict["inspected_tensor"] = key
                        break
        except Exception as exc:
            provenance_dict["inspect_error"] = str(exc)

    report = {
        "status": "ok",
        "elapsed_sec": round(time.time() - start, 3),
        "curated_count": len(curated),
        "curated_pack_path": str(curated_path),
        "eval_isolation": {
            "isolated": isolation.isolated,
            "overlap_count": isolation.overlap_count,
        },
        "checkpoint_provenance": provenance_dict,
        "latent_isotropy_diagnostics": latent_diag,
    }
    report_path = out_dir / "onecore_v3_curator_report.json"
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
