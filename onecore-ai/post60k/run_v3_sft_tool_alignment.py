"""Post-60K SFT + Tool-Trace Alignment runner for OneCore V3 (onecore-v3-corrected-spec-3).

- Strictly aligns assistant responses and JSON tool calls matching tool_runtime.ALLOWED_TOOLS
  and parse_tool_call contract: {"tool": "<name>", "arguments": {...}}.
- Masks prompt tokens with label = -100 so gradient updates focus solely on responses & tool calls.
- Atomically saves checkpoints matching scripts/run_kaggle_v3_training.py's exact schema.
"""
from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path
from typing import Dict, List, Tuple, Any

try:
    import torch
    import torch.nn as nn
    import torch.nn.functional as F
except ModuleNotFoundError:  # pragma: no cover
    torch = None
    nn = None
    F = None

ALLOWED_TOOLS = (
    "math_eval",
    "json_extract",
    "text_stats",
    "current_datetime",
    "web_search",
    "knowledge_save",
    "knowledge_recall",
    "environment_status",
    "request_capability",
    "app_scaffold",
    "browser_session",
    "request_user_takeover",
    "export_file",
    "delegate_thread",
    "arabic_check",
    "ground_cite",
)
ARCHITECTURE_VERSION = "onecore-v3-corrected-spec-3"


def extract_tool_calls(text: str) -> List[Dict[str, Any]]:
    """Extract JSON tool call objects from markdown fences or raw JSON."""
    calls: List[Dict[str, Any]] = []
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    candidates = fenced if fenced else ([text.strip()] if text.strip().startswith("{") else [])
    for raw in candidates:
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and ("tool" in obj or "name" in obj):
            tool_name = obj.get("tool") or obj.get("name")
            args = obj.get("arguments", obj.get("args", obj.get("params", {})))
            if isinstance(tool_name, str) and isinstance(args, dict):
                calls.append({"tool": tool_name, "arguments": args})
    return calls


def validate_sft_jsonl(path: Path) -> Dict[str, Any]:
    """Validate every record and tool call in the SFT JSONL file."""
    total = 0
    tool_calls = 0
    seen_tools = set()
    errors: List[str] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        total += 1
        rec = json.loads(line)
        msgs = rec.get("messages", [])
        if not msgs:
            errors.append(f"line {line_no}: empty messages")
            continue
        for msg in msgs:
            if msg.get("role") == "assistant":
                for call in extract_tool_calls(msg.get("content", "")):
                    tool_calls += 1
                    tname = call["tool"]
                    if tname not in ALLOWED_TOOLS:
                        errors.append(f"line {line_no}: disallowed tool {tname!r}")
                    else:
                        seen_tools.add(tname)
    return {
        "examples": total,
        "tool_calls": tool_calls,
        "covered_tools": sorted(seen_tools),
        "missing_tools": sorted(set(ALLOWED_TOOLS) - seen_tools),
        "errors": errors,
    }


def build_masked_example(
    prompt_ids: List[int],
    response_ids: List[int],
    max_seq_len: int = 512,
    ignore_index: int = -100,
    bos_id: int | None = None,
    eos_id: int | None = None,
) -> Tuple[torch.Tensor, torch.Tensor]:
    """Concatenate prompt + response and mask prompt tokens with ignore_index (-100).

    `bos_id` / `eos_id` are the model's control ids: inference starts every prompt with BOS and stops at EOS, so SFT must show both or the
    model is never taught to stop. A response cut by `max_seq_len` gets no EOS."""
    head = [] if bos_id is None else [bos_id]
    tail = [] if eos_id is None else [eos_id]
    ids = (head + prompt_ids + response_ids + tail)[:max_seq_len]
    labels = ([ignore_index] * (len(head) + len(prompt_ids)) + response_ids + tail)[:max_seq_len]
    return torch.tensor(ids, dtype=torch.long), torch.tensor(labels, dtype=torch.long)


def response_only_ce_loss(logits: torch.Tensor, labels: torch.Tensor, ignore_index: int = -100) -> torch.Tensor:
    """Standard shifted next-token cross-entropy strictly on unmasked response tokens."""
    shift_logits = logits[:, :-1, :].contiguous()
    shift_labels = labels[:, 1:].contiguous()
    return F.cross_entropy(
        shift_logits.view(-1, shift_logits.size(-1)),
        shift_labels.view(-1),
        ignore_index=ignore_index,
    )


def save_v3_checkpoint_atomic(
    path: Path,
    model: nn.Module,
    optimizer: torch.optim.Optimizer,
    step: int,
    best_loss: float,
    data_mode: str = "sft_tool_alignment",
    config: Dict[str, Any] | None = None,
    extra: Dict[str, Any] | None = None,
) -> None:
    """Atomically save a checkpoint compatible with run_kaggle_v3_training.py.

    ``extra`` fields (for example ``stage`` or ``best_val_loss``) are stored at
    the top level so a resumed round can read them back.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: Dict[str, Any] = {
        "step": step,
        "global_step": step,
        "data_mode": data_mode,
        "model_state_dict": model.state_dict(),
        "optimizer_state_dict": optimizer.state_dict(),
        "best_loss": float(best_loss),
        "architecture_version": ARCHITECTURE_VERSION,
        "rng_state": {"torch": torch.get_rng_state().cpu()},
        "config": config or {},
    }
    if extra:
        payload.update(extra)
    tmp = path.with_suffix(path.suffix + ".tmp")
    torch.save(payload, tmp)
    tmp.replace(path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate and prepare OneCore V3 Post-60K SFT dataset.")
    parser.add_argument("--dataset", type=Path, required=True, help="Path to sft_dataset_ar_en_tools.jsonl")
    args = parser.parse_args()
    summary = validate_sft_jsonl(args.dataset)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if summary["errors"] or summary["missing_tools"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
