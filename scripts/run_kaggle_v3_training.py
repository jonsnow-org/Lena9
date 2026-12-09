from __future__ import annotations
import gc

import glob
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import torch
from datasets import load_dataset

# Ensure onecore package is importable both locally and on Kaggle
REPO_ROOT = Path(__file__).resolve().parent.parent
for candidate_src in (
    REPO_ROOT / "onecore-ai" / "src",
    Path("/kaggle/working/Lena9/onecore-ai/src"),
):
    if candidate_src.exists() and str(candidate_src) not in sys.path:
        sys.path.insert(0, str(candidate_src))

try:
    from onecore.v3 import OneCoreV3Config
except ImportError:
    from onecore.v3 import V3Config as OneCoreV3Config

from onecore.v3 import OneCoreV3Objective, V3ObjectiveWeights, train_v3_joint_step
from onecore.v3.donor_discovery import discover_hf_swiglu_donors, rank_donor_candidates
from onecore.v3.tool_runtime import evaluate_two_step_workflow

WORKING_CHECKPOINT = Path("/kaggle/working/onecore_v3_kaggle_checkpoint.pt")
REPORT_PATH = Path("/kaggle/working/onecore_v3_kaggle_report.json")
MAX_TOTAL_STEPS = 20000
STEPS_PER_RUN_GPU = 1000
STEPS_PER_RUN_CPU = 100
LOG_EVERY = 25
SAVE_EVERY = 100
TLDM_WEIGHT = 0.15
ADOPTED_TOKENIZER_NAME = "onecore-tokenizer-text32000-adopted-20261128.json"
ADOPTED_TOKENIZER_SHA256 = "569f1b61e017dcf5c8ba9fef22a8002cc48d5ea3c26504bdae83f53834d00e76"
PRIMARY_DECOMPOSITION_DONOR = "Qwen/Qwen3-0.6B-Base"
GRAFT_CANDIDATE_PATH = Path("/kaggle/working/onecore_v3_reconstructed_graft.pt")

def find_adopted_tokenizer() -> Path | None:
    """Locate ADOPTED_TOKENIZER_NAME in the repository, /kaggle/working, or /kaggle/input/**."""
    direct_candidates = [
        Path("/kaggle/working/Lena9") / ADOPTED_TOKENIZER_NAME,
        Path("/kaggle/working/Lena9/assets") / ADOPTED_TOKENIZER_NAME,
        REPO_ROOT / ADOPTED_TOKENIZER_NAME,
        REPO_ROOT / "assets" / ADOPTED_TOKENIZER_NAME,
        Path("/kaggle/working") / ADOPTED_TOKENIZER_NAME,
    ]
    for candidate in direct_candidates:
        if candidate.is_file():
            return candidate
    for pattern in (
        f"/kaggle/working/Lena9/**/{ADOPTED_TOKENIZER_NAME}",
        f"/kaggle/working/**/{ADOPTED_TOKENIZER_NAME}",
        f"/kaggle/input/**/{ADOPTED_TOKENIZER_NAME}",
    ):
        matches = sorted(glob.glob(pattern, recursive=True))
        if matches:
            return Path(matches[0])
    return None
    

def find_resume_checkpoint() -> Path | None:
    """Locate an existing checkpoint in /kaggle/working or /kaggle/input."""
    if WORKING_CHECKPOINT.exists():
        return WORKING_CHECKPOINT
    input_matches = sorted(
        glob.glob("/kaggle/input/**/onecore_v3_kaggle_checkpoint.pt", recursive=True)
    )
    if input_matches:
        return Path(input_matches[0])
    return None


def inspect_and_try_decompose_donors(
    cfg: OneCoreV3Config,
) -> dict[str, Any]:
    """Discover/rank HF SwiGLU donors and safely attempt top-donor decomposition."""
    candidates = discover_hf_swiglu_donors(max_params=1_200_000_000, limit=10)
    ranked_donors = rank_donor_candidates(candidates)
    top_donor_id = None
    if ranked_donors:
        first = ranked_donors[0]
        top_donor_id = first.get("model_id") or first.get("repo_id") if isinstance(first, dict) else getattr(first, "model_id", None) or getattr(first, "repo_id", None)


    decomposition_result: dict[str, Any] = {
        "candidate_count": len(candidates),
        "ranked_count": len(ranked_donors),
        "top_donor": top_donor_id,
        "decomposition_attempted": False,
        "decomposition_status": "skipped_no_candidates" if not top_donor_id else "pending",
    }

        decomposition_result["decomposition_attempted"] = True
        decomposition_result["primary_donor"] = PRIMARY_DECOMPOSITION_DONOR
        decomposition_result["candidate_output"] = str(GRAFT_CANDIDATE_PATH)
        try:
            from onecore.v3.donor_weight_decomposition import run_decomposition
    
            tokenizer_path = find_adopted_tokenizer()
            expected_sha = ADOPTED_TOKENIZER_SHA256
            if tokenizer_path and expected_sha:
                decomposition_result["tokenizer_path"] = str(tokenizer_path)
                output = run_decomposition(
                    tokenizer_path=tokenizer_path,
                    expected_sha=expected_sha,
                    candidate_output=GRAFT_CANDIDATE_PATH,
                    donor_repo=PRIMARY_DECOMPOSITION_DONOR,
                )
                decomposition_result["decomposition_status"] = "ok"
                decomposition_result["decomposition_output"] = str(output)
            else:
                decomposition_result["decomposition_status"] = (
                    "skipped_missing_tokenizer_or_sha"
                )
        except Exception as exc:
            decomposition_result["decomposition_status"] = f"safe_error: {exc}"

    return decomposition_result


def save_checkpoint(
    path: Path,
    model: torch.nn.Module,
    optimizer: torch.optim.Optimizer,
    step: int,
    loss_history: list[dict[str, float | int]],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    torch.save(
        {
            "step": step,
            "model_state_dict": model.state_dict(),
            "optimizer_state_dict": optimizer.state_dict(),
            "loss_history": loss_history,
        },
        path,
    )


def main() -> None:
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"[OneCore v3] Using device: {device}")

    cfg = OneCoreV3Config()
    model = cfg.build_model().to(device)
    weights = V3ObjectiveWeights(tldm_diffusion=TLDM_WEIGHT)
    objective = OneCoreV3Objective(model, weights=weights).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=1e-4)

    # 1. Auto-resume checkpoint if present
    start_step = 1
    loss_history: list[dict[str, float | int]] = []
    resume_path = find_resume_checkpoint()
    if resume_path is not None:
        print(f"[OneCore v3] Resuming from checkpoint: {resume_path}")
        ckpt = torch.load(resume_path, map_location=device)
        if "model_state_dict" in ckpt:
            model.load_state_dict(ckpt["model_state_dict"], strict=False)
        if "optimizer_state_dict" in ckpt:
            optimizer.load_state_dict(ckpt["optimizer_state_dict"])
        start_step = int(ckpt.get("step", 0)) + 1
        loss_history = list(ckpt.get("loss_history", []))
        print(f"[OneCore v3] Resumed at step {start_step}")
    else:
        print("[OneCore v3] No existing checkpoint found; starting from step 1"
    if start_step > MAX_TOTAL_STEPS:
        print(f"[OneCore v3] Training already reached max total steps ({MAX_TOTAL_STEPS}); exiting.")
        return
    steps_per_run = STEPS_PER_RUN_GPU if device.type == "cuda" else STEPS_PER_RUN_CPU
    end_step = min(MAX_TOTAL_STEPS, start_step + steps_per_run - 1)
    
    # 2. Multi-donor inspection and safe top-donor decomposition
    donor_info = inspect_and_try_decompose_donors(cfg)
    print(f"[OneCore v3] Donor inspection: {json.dumps(donor_info)}")

    primary_merge_applied = False
    if (
        resume_path is None
        and donor_info.get("decomposition_status") == "ok"
        and GRAFT_CANDIDATE_PATH.is_file()
    ):
        graft_payload = torch.load(GRAFT_CANDIDATE_PATH, map_location=device)
        graft_state = (
            graft_payload["model_state_dict"]
            if isinstance(graft_payload, dict) and "model_state_dict" in graft_payload
            else (
                graft_payload["state_dict"]
                if isinstance(graft_payload, dict) and "state_dict" in graft_payload
                else graft_payload
            )
        )
        model.load_state_dict(graft_state, strict=False)
        primary_merge_applied = True
        print(f"[OneCore v3] Loaded primary merged graft weights from {GRAFT_CANDIDATE_PATH}")
        
    # 3. 500-step real training loop across 5 families + Native T-LDM (0.15)
    stream_ds = load_dataset(
        "HuggingFaceFW/fineweb-2",
        name="arb_Arab",
        split="train",
        streaming=True,
    )
    stream_iter = iter(stream_ds)

    def get_text_batch(batch_size: int = 2, seq_len: int = 64) -> torch.Tensor:
        nonlocal stream_iter
        rows: list[list[int]] = []
        while len(rows) < batch_size:
            try:
                sample = next(stream_iter)
            except StopIteration:
                stream_iter = iter(stream_ds)
                sample = next(stream_iter)
            text = sample.get("text", "") if isinstance(sample, dict) else ""
            tokens = [b % cfg.vocab_size for b in text.encode("utf-8")[:seq_len]]
            if len(tokens) < seq_len:
                tokens.extend([0] * (seq_len - len(tokens)))
            rows.append(tokens)
        return torch.tensor(rows, dtype=torch.long, device=device)

    audio_sr = int(getattr(cfg, "audio_sample_rate", 16000))
    audio_len = max(160, audio_sr // 10)

    for step in range(start_step, end_step + 1):
        micro_batches = [
            SimpleNamespace(family="text", batch={"text": {"input_ids": get_text_batch()}}),
            SimpleNamespace(
                family="tool",
                batch={"tool": {"input_ids": torch.randint(0, cfg.vocab_size, (2, 16), device=device)}},
            ),
            SimpleNamespace(
                family="image",
                batch={"image": {"images": torch.randn(2, 3, 64, 64, device=device)}},
            ),
            SimpleNamespace(
                family="audio",
                batch={
                    "audio": {
                        "waveform": torch.randn(2, 1, audio_len, device=device),
                        "sample_rate": audio_sr,
                    }
                },
            ),
            SimpleNamespace(
                family="video",
                batch={"video": {"frames": torch.randn(2, 2, 3, 64, 64, device=device)}},
            ),
        ]

        metrics = train_v3_joint_step(model, optimizer, micro_batches, objective=objective)
        if isinstance(metrics, dict):
            loss_val = float(metrics.get("total", metrics.get("text/language_loss", 0.0)))
            lang_loss = float(metrics.get("text/language_loss", 0.0))
            tldm_loss = float(metrics.get("text/tldm_loss", 0.0))
            grad_norm = float(metrics.get("gradient_norm", 0.0))
        else:
            loss_val = float(metrics)
            lang_loss = tldm_loss = grad_norm = 0.0
        if step % LOG_EVERY == 0 or step == end_step:
            loss_history.append({"step": step, "loss": loss_val, "text/language_loss": lang_loss, "text/tldm_loss": tldm_loss, "gradient_norm": grad_norm})
            print(f"[OneCore v3] step={step}/{end_step} loss={loss_val:.6f} text/language_loss={lang_loss:.6f} text/tldm_loss={tldm_loss:.6f} gradient_norm={grad_norm:.6f}")

        if step % SAVE_EVERY == 0 or step == end_step:
            save_checkpoint(WORKING_CHECKPOINT, model, optimizer, step, loss_history)
            print(f"[OneCore v3] Saved checkpoint at step {step} -> {WORKING_CHECKPOINT}")

    # Save final checkpoint even if resumed past TOTAL_STEPS
    if start_step > MAX_TOTAL_STEPS:
        save_checkpoint(WORKING_CHECKPOINT, model, optimizer, MAX_TOTAL_STEPS, loss_history)

    # 4. Evaluate two-step workflow and save full report with SHA-256 fingerprint
    workflow_steps = [
        {"tool": "math_eval", "arguments": {"expression": "10 + 5"}},
        {"tool": "math_eval", "arguments": {"expression": "$step1.result * 2"}},
    ]
    workflow_eval = evaluate_two_step_workflow(workflow_steps)

    report: dict[str, Any] = {
        "device": str(device),
        "total_steps": end_step,
        "target_total_steps": MAX_TOTAL_STEPS,
        "tldm_weight": TLDM_WEIGHT,
        "resumed_from": str(resume_path) if resume_path is not None else None,
        "checkpoint_path": str(WORKING_CHECKPOINT),
        "donor_inspection": donor_info,
        "primary_merge_applied": primary_merge_applied,
        "loss_history": loss_history,
        "workflow_evaluation": workflow_eval,
    }
    canonical_payload = json.dumps(report, sort_keys=True, ensure_ascii=False)
    report["sha256"] = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[OneCore v3] Report saved to {REPORT_PATH} (sha256={report['sha256']})")
    for obj in (stream_iter, stream_ds):
       close_fn = getattr(obj, "close", None)
       if callable(close_fn):
           try:
               close_fn()
           except Exception:
               pass
    del stream_iter, stream_ds
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()

if __name__ == "__main__":
    main()
    sys.exit(0)
