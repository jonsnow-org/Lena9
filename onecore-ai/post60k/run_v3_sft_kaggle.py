"""Self-contained response-only SFT + tool-trace alignment runner for OneCore V3 (step 60,000+).

Loads the exact checkpoint/tokenizer layout used by scripts/run_kaggle_v3_eval_quant.py,
trains strictly on assistant responses & JSON tool calls (prompt tokens masked with -100),
and saves a new atomic checkpoint (onecore_v3_sft_checkpoint.pt) without overwriting the
original 60,000-step pretraining checkpoint.
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import torch
import torch.nn.functional as F

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
for p in (str(HERE), str(REPO_ROOT / "onecore-ai" / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

try:
    from onecore.v3 import OneCoreV3Config, OneCoreV3Model
except ImportError:
    from onecore.v3 import OneCoreV3 as OneCoreV3Model, V3Config as OneCoreV3Config

from quantize_v3_int8_int4 import compress_state_dict
from run_v3_sft_tool_alignment import (
    ARCHITECTURE_VERSION,
    build_masked_example,
    save_v3_checkpoint_atomic,
    validate_sft_jsonl,
)

CHECKPOINT_NAME = "onecore_v3_kaggle_checkpoint.pt"


def find_latest_checkpoint() -> Path:
    candidates: List[Path] = []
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
        raise FileNotFoundError(f"Could not locate {CHECKPOINT_NAME}")
    return max(candidates, key=lambda p: p.stat().st_mtime)


def find_tokenizer_file() -> Path:
    for pattern in (
        "/kaggle/input/**/onecore-v3-tokenizer-run605-vocab32000.json",
        "/kaggle/input/**/onecore-v3-tokenizer*.json",
    ):
        matches = sorted(Path(p) for p in glob.glob(pattern, recursive=True) if Path(p).is_file())
        if matches:
            return matches[0]
    raise FileNotFoundError("Could not locate onecore-v3-tokenizer*.json")


def render_turn_pairs(record: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Convert multi-turn messages into (prompt_prefix, assistant_reply) training pairs."""
    pairs: List[Tuple[str, str]] = []
    history: List[str] = []
    for msg in record.get("messages", []):
        role = msg.get("role", "")
        content = msg.get("content", "")
        if role == "assistant":
            prompt = "\n".join(history) + "\nAssistant:"
            pairs.append((prompt, " " + content))
        history.append(f"{role.capitalize()}: {content}")
    return pairs


def extract_logits(output: Any) -> torch.Tensor:
    if isinstance(output, torch.Tensor):
        return output
    if isinstance(output, dict) and "logits" in output:
        return output["logits"]
    if hasattr(output, "logits"):
        return output.logits
    if isinstance(output, (tuple, list)) and len(output) > 0:
        return output[0]
    raise TypeError(f"Unsupported model output type: {type(output)}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, default=HERE / "sft_dataset_ar_en_tools.jsonl")
    parser.add_argument("--checkpoint", type=Path, default=None)
    parser.add_argument("--tokenizer", type=Path, default=None)
    parser.add_argument("--output-ckpt", type=Path, default=Path("/kaggle/working/onecore_v3_sft_checkpoint.pt"))
    parser.add_argument("--output-report", type=Path, default=Path("/kaggle/working/onecore_v3_sft_report.json"))
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--lr", type=float, default=2e-5)
    parser.add_argument("--max-seq-len", type=int, default=512)
    args = parser.parse_args()

    summary = validate_sft_jsonl(args.dataset)
    if summary["errors"] or summary["missing_tools"]:
        raise RuntimeError(f"Invalid SFT dataset: {summary}")

    device = "cuda" if torch.cuda.is_available() else "cpu"
    ckpt_path = args.checkpoint or find_latest_checkpoint()
    tok_path = args.tokenizer or find_tokenizer_file()

    from tokenizers import Tokenizer
    tok = Tokenizer.from_file(str(tok_path))

    payload = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    raw_cfg = payload.get("config") or {}
    config = OneCoreV3Config.from_dict(raw_cfg) if isinstance(raw_cfg, dict) and hasattr(OneCoreV3Config, "from_dict") else (OneCoreV3Config(**raw_cfg) if isinstance(raw_cfg, dict) else raw_cfg)

    model = OneCoreV3Model(config).to(device)
    state_dict = payload.get("model_state_dict") or payload.get("model") or payload
    model.load_state_dict(state_dict, strict=False)
    model.train()

    samples: List[Tuple[torch.Tensor, torch.Tensor]] = []
    for line in args.dataset.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        for prompt_text, reply_text in render_turn_pairs(rec):
            p_ids = tok.encode(prompt_text).ids
            r_ids = tok.encode(reply_text).ids
            if not r_ids:
                continue
            ids, labels = build_masked_example(p_ids, r_ids, max_seq_len=args.max_seq_len)
            if (labels != -100).sum().item() >= 2 and ids.numel() >= 3:
                samples.append((ids, labels))

    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=0.01)
    total_steps = max(1, len(samples) * args.epochs)
    start_step = int(payload.get("global_step") or payload.get("step") or 0)
    step = start_step
    losses: List[float] = []

    for epoch in range(args.epochs):
        for idx, (ids, labels) in enumerate(samples):
            progress = (epoch * len(samples) + idx) / total_steps
            lr_now = args.lr * (0.1 + 0.9 * 0.5 * (1.0 + math.cos(math.pi * progress)))
            for pg in optimizer.param_groups:
                pg["lr"] = lr_now
            x = ids.unsqueeze(0).to(device)
            y = labels.unsqueeze(0).to(device)
            optimizer.zero_grad(set_to_none=True)
            logits = extract_logits(model(x))
            shift_logits = logits[:, :-1, :].contiguous()
            shift_labels = y[:, 1:].contiguous()
            loss = F.cross_entropy(
                shift_logits.view(-1, shift_logits.size(-1)),
                shift_labels.view(-1),
                ignore_index=-100,
            )
            if torch.isfinite(loss):
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                optimizer.step()
                losses.append(float(loss.item()))
                step += 1

    best_loss = min(losses) if losses else float("nan")
    save_v3_checkpoint_atomic(
        args.output_ckpt,
        model,
        optimizer,
        step=step,
        best_loss=best_loss,
        data_mode="sft_tool_alignment",
        config=config.to_dict() if hasattr(config, "to_dict") else raw_cfg,
    )

    _, q8 = compress_state_dict(model.state_dict(), mode="int8")
    _, q4 = compress_state_dict(model.state_dict(), mode="int4", group_size=128)
    report = {
        "status": "completed",
        "architecture_version": ARCHITECTURE_VERSION,
        "device": device,
        "start_step": start_step,
        "end_step": step,
        "epochs": args.epochs,
        "num_pairs": len(samples),
        "start_loss": round(losses[0], 6) if losses else None,
        "final_loss": round(losses[-1], 6) if losses else None,
        "best_loss": round(best_loss, 6) if losses else None,
        "dataset_summary": summary,
        "weight_compression_int8_int4": {
            "int8": q8.__dict__,
            "int4": q4.__dict__,
        },
        "output_checkpoint": str(args.output_ckpt),
    }
    args.output_report.parent.mkdir(parents=True, exist_ok=True)
    args.output_report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
