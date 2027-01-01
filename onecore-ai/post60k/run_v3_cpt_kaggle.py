#!/usr/bin/env python3
"""Isolated Continued Pretraining (CPT) for OneCore V3 on new clean corpora.

Starts strictly from an existing CPT checkpoint (resume) or the frozen 60K base
checkpoint (`onecore_v3_kaggle_checkpoint.pt`). Never reads or overwrites SFT
checkpoints (`onecore_v3_sft_*.pt`) or the frozen 60K base checkpoint.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import torch
import torch.nn.functional as F

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
SRC_DIR = REPO_ROOT / "onecore-ai" / "src"
for p in (str(HERE), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

try:
    from onecore.v3 import OneCoreV3Config, OneCoreV3Model
except ImportError:
    from onecore.v3 import OneCoreV3 as OneCoreV3Model, V3Config as OneCoreV3Config
from onecore.v3.core import BOS, EOS
from onecore.v3.train_speedups import build_fast_adamw, chunked_cross_entropy, pack_token_sequences
from run_v3_sft_tool_alignment import ARCHITECTURE_VERSION, save_v3_checkpoint_atomic

BASE_CHECKPOINT_NAME = "onecore_v3_kaggle_checkpoint.pt"
CPT_CHECKPOINT_NAME = "onecore_v3_cpt_checkpoint.pt"
CPT_BEST_CHECKPOINT_NAME = "onecore_v3_cpt_best.pt"


def detect_device() -> tuple[torch.device, str]:
    if torch.cuda.is_available():
        return torch.device("cuda"), "cuda"
    try:
        import torch_xla.core.xla_model as xm  # type: ignore

        return xm.xla_device(), "xla"
    except Exception:
        pass
    return torch.device("cpu"), "cpu"


def find_start_checkpoint() -> tuple[Path, bool]:
    """Return (checkpoint_path, is_resuming_cpt). Never touches SFT files."""
    search_roots = [Path("/kaggle/input"), Path("/kaggle/working")]
    for ckpt_name, is_cpt in ((CPT_CHECKPOINT_NAME, True), (BASE_CHECKPOINT_NAME, False)):
        matches: list[Path] = []
        for root in search_roots:
            if root.exists():
                matches.extend(root.rglob(ckpt_name))
        if matches:
            matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return matches[0], is_cpt
    raise FileNotFoundError(
        f"Neither {CPT_CHECKPOINT_NAME} nor {BASE_CHECKPOINT_NAME} found under /kaggle/input or /kaggle/working."
    )


def find_tokenizer_path() -> Path | None:
    patterns = (
        "onecore-v3-tokenizer-run605-vocab32000.json",
        "*onecore*tokenizer*.json",
        "tokenizer.json",
        "onecore_v3_tokenizer.json",
        "*tokenizer*.json",
    )
    for root in (Path("/kaggle/input"), Path("/kaggle/working"), REPO_ROOT):
        if not root.exists():
            continue
        for pat in patterns:
            matches = sorted(root.rglob(pat))
            if matches:
                return matches[0]
    return None


def _clean_text(text: str, min_chars: int = 80, max_chars: int = 4000) -> str | None:
    cleaned = "".join(ch if (ch.isprintable() or ord(ch) in (9, 10, 13)) else " " for ch in (text or ""))
    text = " ".join(cleaned.split()).strip()
    if len(text) < min_chars:
        return None
    useful = sum(1 for ch in text if ch.isalnum() or (0x0600 <= ord(ch) <= 0x06FF))
    if useful / max(1, len(text)) < 0.45:
        return None
    return text[:max_chars]


def collect_cpt_documents(
    max_per_source: int = 40000,
    seed: int = 2027,
) -> tuple[list[str], dict[str, Any]]:
    """Stream real, clean, deduplicated multilingual/code/math corpora from HF."""
    from datasets import load_dataset

    sources: list[tuple[str, str, str | None, str, str, int]] = [
        ("fineweb_edu_en", "HuggingFaceFW/fineweb-edu", "sample-10BT", "train", "text", max_per_source),
        ("wiki_en", "wikimedia/wikipedia", "20231101.en", "train", "text", max_per_source),
        ("wiki_ar", "wikimedia/wikipedia", "20231101.ar", "train", "text", max_per_source),
        ("arabic_alpaca", "freedomintelligence/alpaca-gpt4-arabic", None, "train", "conversations", min(max_per_source, 40000)),
        ("english_alpaca", "yahma/alpaca-cleaned", None, "train", "output", min(max_per_source, 25000)),
        ("python_code", "iamtarun/python_code_instructions_18k_alpaca", None, "train", "output", min(max_per_source, 18000)),
        ("code_alpaca", "sahil2801/CodeAlpaca-20k", None, "train", "output", min(max_per_source, 20000)),
        ("gsm8k", "openai/gsm8k", "main", "train", "answer", min(max_per_source, 7473)),
        ("metamath_qa", "meta-math/MetaMathQA", None, "train", "response", min(max_per_source, 20000)),
        ("function_calling", "Saxo/alpaca_function_calling_dataset", None, "train", "output", min(max_per_source, 6000)),
    ]

    docs: list[str] = []
    seen_hashes: set[str] = set()
    counts: dict[str, int] = {}
    errors: list[dict[str, str]] = []

    for label, repo, config, split, field, limit in sources:
        added = 0
        print(f"[cpt data] loading {label} ({repo}, limit={limit})...", flush=True)
        try:
            kwargs: dict[str, Any] = {"split": split, "streaming": True}
            ds = load_dataset(repo, config, **kwargs) if config else load_dataset(repo, **kwargs)
            for row in ds:
                if added >= limit:
                    break
                raw = row.get(field)
                if label == "arabic_alpaca" and isinstance(raw, list):
                    raw = " ".join(str(m.get("value") or "") for m in raw if isinstance(m, dict)).strip()
                elif label == "metamath_qa":
                    q = str(row.get("query") or "").strip()
                    raw = f"Question: {q} Solution: {raw or ''}".strip()
                elif label in ("code_alpaca", "python_code", "english_alpaca", "function_calling"):
                    inst = str(row.get("instruction") or "").strip()
                    raw = f"{inst}\n{raw or ''}".strip()
                elif label == "gsm8k":
                    q = str(row.get("question") or "").strip()
                    raw = f"Question: {q}\nSolution: {raw or ''}".strip()
                cleaned = _clean_text(str(raw or ""))
                if not cleaned:
                    continue
                digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
                if digest in seen_hashes:
                    continue
                seen_hashes.add(digest)
                docs.append(cleaned)
                added += 1
            counts[label] = added
            print(f"[cpt data] {label}: added={added} (total={len(docs)})", flush=True)
        except Exception as exc:
            counts[label] = added
            errors.append({"source": label, "repo": repo, "error": f"{type(exc).__name__}: {exc}"})
            print(f"[cpt data][warn] {label} failed after {added}: {exc}", flush=True)

    tools_path = HERE / "sft_dataset_ar_en_tools.jsonl"
    if tools_path.exists():
        # Include 16 tools (browser_session, request_user_takeover, arabic_check, ground_cite, delegate_thread, export_file)
        added = 0
        try:
            with tools_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    if added >= max_per_source:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    obj = json.loads(line)
                    raw = " ".join(str(obj.get(k) or "") for k in ("prompt", "instruction", "input", "tool_call", "completion", "response", "output", "text") if obj.get(k)) if isinstance(obj, dict) else str(obj)
                    if not raw and isinstance(obj, dict):
                        raw = json.dumps(obj, ensure_ascii=False)
                    cleaned = _clean_text(raw)
                    if not cleaned:
                        continue
                    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
                    if digest in seen_hashes:
                        continue
                    seen_hashes.add(digest)
                    docs.append(cleaned)
                    added += 1
            counts["local_tools_16"] = added
            print(f"[cpt data] local_tools_16: added={added} (total={len(docs)})", flush=True)
        except Exception as exc:
            counts["local_tools_16"] = added
            errors.append({"source": "local_tools_16", "repo": str(tools_path), "error": f"{type(exc).__name__}: {exc}"})
            print(f"[cpt data][warn] local_tools_16 failed after {added}: {exc}", flush=True)

    if len(docs) < 500:
        raise RuntimeError(
            f"CPT aborted: zero-synthetic-fallback policy requires >=500 real docs, got {len(docs)}. Errors: {errors}"
        )

    rng = random.Random(seed)
    rng.shuffle(docs)
    return docs, {"source_counts": counts, "total_unique_docs": len(docs), "errors": errors}


def encode_doc(text: str, tokenizer: Any, max_seq_len: int) -> list[int]:
    ids = tokenizer.encode(text).ids if tokenizer is not None else list(text.encode("utf-8"))
    ids = [BOS] + ids[: max_seq_len - 2] + [EOS]
    return ids


def save_cpt_checkpoint(
    model: Any,
    optimizer: torch.optim.Optimizer,
    config: Any,
    output_path: str | Path,
    step: int,
    best_val_loss: float,
) -> None:
    """Write the CPT checkpoint with the canonical SFT-compatible writer."""
    save_v3_checkpoint_atomic(
        Path(output_path),
        model,
        optimizer,
        step=int(step),
        best_loss=float(best_val_loss),
        data_mode="cpt",
        config=config.to_dict() if hasattr(config, "to_dict") else (config or {}),
        extra={
            "stage": "cpt",
            "architecture_version": ARCHITECTURE_VERSION,
            "best_val_loss": float(best_val_loss),
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Isolated OneCore V3 Continued Pretraining (CPT)")
    parser.add_argument("--max-runtime-hours", type=float, default=11.0)
    parser.add_argument("--lr", type=float, default=1e-5)
    parser.add_argument("--min-lr", type=float, default=2e-6)
    parser.add_argument("--grad-accum", type=int, default=8)
    parser.add_argument("--max-seq-len", type=int, default=512)
    parser.add_argument("--max-per-source", type=int, default=40000)
    parser.add_argument("--eval-every", type=int, default=250)
    parser.add_argument("--save-every", type=int, default=500)
    parser.add_argument("--output-ckpt", type=str, default=f"/kaggle/working/{CPT_CHECKPOINT_NAME}")
    parser.add_argument("--output-best", type=str, default=f"/kaggle/working/{CPT_BEST_CHECKPOINT_NAME}")
    parser.add_argument("--output-report", type=str, default="/kaggle/working/onecore_v3_cpt_report.json")
    args = parser.parse_args()

    t0 = time.time()
    device, device_kind = detect_device()
    print(f"[cpt device] kind={device_kind} device={device}", flush=True)

    ckpt_path, is_resuming_cpt = find_start_checkpoint()
    print(f"[cpt ckpt] loading {ckpt_path} (resume_cpt={is_resuming_cpt})", flush=True)
    payload = torch.load(ckpt_path, map_location="cpu", weights_only=False)

    cfg_raw = payload.get("config") or payload.get("model_config") or {}
    if hasattr(OneCoreV3Config, "from_dict"):
        config = OneCoreV3Config.from_dict(cfg_raw)
    else:
        config = OneCoreV3Config(**cfg_raw)
    model = OneCoreV3Model(config).to(device)
    state_dict = payload.get("model_state_dict") or payload.get("state_dict") or payload
    load_res = model.load_state_dict(state_dict, strict=False)
    print(
        f"[cpt ckpt] loaded missing={len(load_res.missing_keys)} unexpected={len(load_res.unexpected_keys)}",
        flush=True,
    )

    tokenizer = None
    tok_path = find_tokenizer_path()
    if tok_path is not None:
        from tokenizers import Tokenizer

        tokenizer = Tokenizer.from_file(str(tok_path))
        print(f"[cpt tokenizer] loaded {tok_path}", flush=True)
    else:
        raise FileNotFoundError("OneCore V3 tokenizer JSON not found under /kaggle/input or /kaggle/working.")

    docs, data_summary = collect_cpt_documents(max_per_source=args.max_per_source)
    val_size = min(200, max(50, len(docs) // 50))
    val_docs = docs[:val_size]
    train_docs = docs[val_size:]

    start_step = int(payload.get("global_step") or payload.get("step") or 60000)
    raw_best = payload.get("best_val_loss", payload.get("best_loss"))
    best_val_loss = (
        float(raw_best)
        if is_resuming_cpt and isinstance(raw_best, (int, float)) and not isinstance(raw_best, bool)
        and math.isfinite(float(raw_best))
        else float("inf")
    )
    optimizer = build_fast_adamw(model.parameters(), lr=args.lr, betas=(0.9, 0.95), weight_decay=0.05, device_kind=device_kind)
    if is_resuming_cpt and isinstance(payload.get("optimizer_state_dict"), dict):
        try:
            optimizer.load_state_dict(payload["optimizer_state_dict"])
            print(f"[cpt ckpt] restored optimizer state (step={start_step})", flush=True)
        except (ValueError, KeyError) as exc:
            print(f"[cpt ckpt][warn] optimizer state could not be restored: {exc}", flush=True)

    def eval_loss() -> float:
        model.eval()
        losses: list[float] = []
        with torch.no_grad():
            for d in val_docs:
                ids = encode_doc(d, tokenizer, args.max_seq_len)
                if len(ids) < 4:
                    continue
                x = torch.tensor([ids[:-1]], dtype=torch.long, device=device)
                y = torch.tensor([ids[1:]], dtype=torch.long, device=device)
                logits = model(x)
                if isinstance(logits, tuple):
                    logits = logits[0]
                if hasattr(logits, "logits"):
                    logits = logits.logits
                loss = F.cross_entropy(logits.view(-1, logits.size(-1)), y.view(-1))
                losses.append(float(loss.item()))
        model.train()
        return sum(losses) / max(1, len(losses))

    val_history: list[dict[str, Any]] = []
    step = start_step
    running_loss = 0.0
    micro = 0
    start_loss: float | None = None
    final_loss: float | None = None
    max_sec = args.max_runtime_hours * 3600.0
    stopped_reason = "completed_epoch"

    optimizer.zero_grad(set_to_none=True)
    model.train()

    xm = None
    if device_kind == "xla":
        import torch_xla.core.xla_model as xm  # type: ignore

    raw_train_seqs = [encode_doc(d, tokenizer, args.max_seq_len) for d in train_docs]
    packed_train_seqs, packing_stats = pack_token_sequences(raw_train_seqs, args.max_seq_len, eos_id=EOS)
    print(f"[cpt packing] {packing_stats}", flush=True)
    total_steps = max(1, len(packed_train_seqs) // args.grad_accum)

    for ids in packed_train_seqs:
        if (time.time() - t0) >= max_sec:
            stopped_reason = f"max_runtime_hours={args.max_runtime_hours}"
            print(f"[cpt stop] reached {stopped_reason} at step={step}", flush=True)
            break

        if len(ids) < 4:
            continue
        x = torch.tensor([ids[:-1]], dtype=torch.long, device=device)
        y = torch.tensor([ids[1:]], dtype=torch.long, device=device)
        logits = model(x)
        if isinstance(logits, tuple):
            logits = logits[0]
        if hasattr(logits, "logits"):
            logits = logits.logits
        loss = chunked_cross_entropy(logits, y, chunk_size=128) / args.grad_accum
        loss.backward()
        running_loss += float(loss.item()) * args.grad_accum
        micro += 1

        if micro % args.grad_accum == 0:
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            if xm is not None:
                xm.optimizer_step(optimizer)
                xm.mark_step()
            else:
                optimizer.step()
            optimizer.zero_grad(set_to_none=True)
            step += 1

            step_loss = running_loss / args.grad_accum
            running_loss = 0.0
            if start_loss is None:
                start_loss = step_loss
            final_loss = step_loss

            progress = min(1.0, (step - start_step) / total_steps)
            lr_now = args.min_lr + 0.5 * (args.lr - args.min_lr) * (1.0 + math.cos(math.pi * progress))
            for pg in optimizer.param_groups:
                pg["lr"] = lr_now

            if step % 50 == 0 or step == start_step + 1:
                print(
                    f"[cpt step {step}] loss={step_loss:.4f} lr={lr_now:.2e} elapsed_min={(time.time()-t0)/60:.1f}",
                    flush=True,
                )

            if step % args.eval_every == 0:
                vl = eval_loss()
                val_history.append({"step": step, "val_loss": round(vl, 6)})
                print(f"[cpt eval {step}] val_loss={vl:.6f} best={best_val_loss:.6f}", flush=True)
                if vl < best_val_loss:
                    best_val_loss = vl
                    save_cpt_checkpoint(model, optimizer, config, args.output_best, step, best_val_loss)
                    print(f"[cpt best] saved {args.output_best} at step={step} val_loss={vl:.6f}", flush=True)

            if step % args.save_every == 0:
                save_cpt_checkpoint(model, optimizer, config, args.output_ckpt, step, best_val_loss)

    save_cpt_checkpoint(model, optimizer, config, args.output_ckpt, step, best_val_loss)
    if not Path(args.output_best).exists():
        shutil.copy2(args.output_ckpt, args.output_best)

    report = {
        "status": "completed",
        "stage": "cpt",
        "architecture_version": ARCHITECTURE_VERSION,
        "device": str(device),
        "device_kind": device_kind,
        "resumed_from": str(ckpt_path),
        "resumed_cpt": is_resuming_cpt,
        "start_step": start_step,
        "end_step": step,
        "train_docs": len(train_docs),
        "val_size": len(val_docs),
        "start_loss": None if start_loss is None else round(start_loss, 6),
        "final_loss": None if final_loss is None else round(final_loss, 6),
        "best_val_loss": None if math.isinf(best_val_loss) else round(best_val_loss, 6),
        "val_loss_history": val_history,
        "data_summary": data_summary,
        "packing_stats": packing_stats,
        "stopped_reason": stopped_reason,
        "runtime_minutes": round((time.time() - t0) / 60.0, 2),
        "output_checkpoint": args.output_ckpt,
        "best_checkpoint": args.output_best,
    }
    Path(args.output_report).write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
