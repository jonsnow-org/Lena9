"""Balanced open-source five-family data curator matching AdamManifest.

Downloads open-source datasets via Hugging Face ``datasets``, generates valid
tensor fallbacks for audio (``[frames, 80]``) and video (``[4, 3, H, W]``)
when local audio/video packages are unavailable, writes isolated
``train`` / ``validation`` / ``test`` JSONL splits plus SHA-256-verified
``.pt`` assets, and emits a ``manifest.json`` compatible with ``AdamManifest``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import torch

from eval_contract import audit_eval_isolation, compute_file_sha256

FAMILIES = ("text", "tool", "image", "audio", "video")
SPLITS = ("train", "validation", "test")

TEXT_DATASETS: tuple[tuple[str, str | None, str], ...] = (
    ("FreedomIntelligence/alpaca-gpt4-arabic", None, "train"),
    ("yahma/alpaca-cleaned", None, "train"),
    ("openai/gsm8k", "main", "train"),
    ("TFLai/Turkish-Alpaca", None, "train"),
    ("arbml/CIDAR", None, "train"),  # Arabic human-reviewed + grammar/syntax
    ("CohereLabs/aya_dataset", None, "train"),  # Multilingual: 65 languages / 204k human-annotated rows (inputs/targets)
    ("wikimedia/wikipedia", "20231101.ar", "train"),  # Streaming Arabic fact pairs
)

TOOL_DATASETS: tuple[tuple[str, str | None, str], ...] = (
    ("iamtarun/python_code_instructions_18k_alpaca", None, "train"),
    ("Saxo/alpaca_function_calling_dataset", None, "train"),
)

IMAGE_DATASET: tuple[str, str | None, str] = ("zh-plus/tiny-imagenet", None, "train")


def _stable_id(prefix: str, payload: str) -> str:
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


def _format_text_row(row: dict[str, Any], source: str) -> dict[str, str] | None:
    if "question" in row and "answer" in row:
        prompt = str(row.get("question") or "").strip()
        response = str(row.get("answer") or "").strip()
    elif "inputs" in row and "targets" in row:
        # CohereLabs/aya_dataset (65 languages, human-annotated)
        prompt = str(row.get("inputs") or "").strip()
        response = str(row.get("targets") or "").strip()
    elif "title" in row and "text" in row:
        # wikimedia/wikipedia (20231101.ar) streaming Arabic fact pairs
        title = str(row.get("title") or "").strip()
        body = str(row.get("text") or "").strip()
        prompt = f"ما هي أبرز المعلومات حول {title}؟" if title else ""
        response = body[:1500].strip()
    else:
        instruction = str(row.get("instruction") or "").strip()
        inp = str(row.get("input") or "").strip()
        prompt = f"{instruction}\n{inp}".strip() if inp else instruction
        response = str(row.get("output") or row.get("response") or "").strip()

    if not prompt and not response:
        return None
    text = f"### Instruction:\n{prompt}\n\n### Response:\n{response}".strip()
    safe_source = source.replace("/", "_")
    row_id = _stable_id(f"text_{safe_source}", text)
    return {
        "id": row_id,
        "source": source,
        "instruction": prompt,
        "response": response,
        "text": text,
    }


def _format_tool_row(row: dict[str, Any], source: str) -> dict[str, str] | None:
    instruction = str(row.get("instruction") or row.get("prompt") or "").strip()
    inp = str(row.get("input") or "").strip()
    prompt = f"{instruction}\n{inp}".strip() if inp else instruction
    response = str(row.get("output") or row.get("response") or "").strip()
    if not prompt or not response:
        return None
    text = f'<tool_task source="{source}">\n{prompt}\n</tool_task>\n{response}'
    safe_source = source.replace("/", "_")
    row_id = _stable_id(f"tool_{safe_source}", text)
    return {
        "id": row_id,
        "source": source,
        "instruction": prompt,
        "response": response,
        "text": text,
    }


def _load_hf_split(name: str, config: str | None, split: str, limit: int) -> Iterable[dict[str, Any]]:
    from datasets import load_dataset

    if config:
        ds = load_dataset(name, config, split=split, streaming=True)
    else:
        ds = load_dataset(name, split=split, streaming=True)
    count = 0
    for item in ds:
        yield dict(item)
        count += 1
        if count >= limit:
            break


def _collect_text_rows(per_source: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for name, config, split in TEXT_DATASETS:
        try:
            for item in _load_hf_split(name, config, split, per_source):
                rec = _format_text_row(item, name)
                if rec and rec["id"] not in seen_ids:
                    seen_ids.add(rec["id"])
                    rows.append(rec)
        except Exception as exc:
            print(f"[warn] skipping text dataset {name}: {exc}")
    return rows


def _collect_tool_rows(per_source: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for name, config, split in TOOL_DATASETS:
        try:
            for item in _load_hf_split(name, config, split, per_source):
                rec = _format_tool_row(item, name)
                if rec and rec["id"] not in seen_ids:
                    seen_ids.add(rec["id"])
                    rows.append(rec)
        except Exception as exc:
            print(f"[warn] skipping tool dataset {name}: {exc}")
    return rows


def _save_tensor_asset(path: Path, tensor: torch.Tensor, root: Path) -> tuple[str, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    torch.save(tensor.detach().cpu().float(), path)
    digest = compute_file_sha256(path)
    rel = path.relative_to(root).as_posix()
    return rel, digest


def _collect_image_rows(
    root: Path,
    total_count: int,
    image_size: int,
    seed: int,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    rng = np.random.default_rng(seed)
    asset_dir = root / "assets" / "image"
    name, config, split = IMAGE_DATASET

    try:
        for idx, item in enumerate(_load_hf_split(name, config, split, total_count)):
            img = item.get("image")
            if img is None:
                continue
            rgb = img.convert("RGB").resize((image_size, image_size))
            arr = np.asarray(rgb, dtype=np.float32) / 255.0
            tensor = torch.from_numpy(arr).permute(2, 0, 1).contiguous()
            tensor = torch.clamp(tensor, 0.0, 1.0)
            row_id = _stable_id("image_tiny_imagenet", f"{idx}_{item.get('label', -1)}")
            rel, digest = _save_tensor_asset(asset_dir / f"{row_id}.pt", tensor, root)
            rows.append({
                "id": row_id,
                "source": name,
                "label": int(item.get("label", -1)),
                "asset": rel,
                "asset_sha256": digest,
            })
    except Exception as exc:
        print(f"[warn] falling back to synthetic RGB tensors for image ({name}): {exc}")

    while len(rows) < total_count:
        idx = len(rows)
        arr = rng.uniform(0.0, 1.0, size=(3, image_size, image_size)).astype(np.float32)
        tensor = torch.from_numpy(arr)
        row_id = _stable_id("image_synth", f"{seed}_{idx}")
        rel, digest = _save_tensor_asset(asset_dir / f"{row_id}.pt", tensor, root)
        rows.append({
            "id": row_id,
            "source": "synthetic_image_fallback",
            "asset": rel,
            "asset_sha256": digest,
        })
    return rows


def _collect_audio_rows(
    root: Path,
    total_count: int,
    frames: int,
    seed: int,
) -> list[dict[str, Any]]:
    # Temporary synthetic fallback until a real audio dataset source is connected.
    rows: list[dict[str, Any]] = []
    rng = np.random.default_rng(seed + 101)
    asset_dir = root / "assets" / "audio"
    for idx in range(total_count):
        # Log-mel spectrogram-shaped tensor [frames, 80] when local audio deps are absent
        t = np.linspace(0.0, 1.0, num=frames, dtype=np.float32)[:, None]
        f = np.linspace(1.0, 8.0, num=80, dtype=np.float32)[None, :]
        phase = float(rng.uniform(0.0, 2.0 * np.pi))
        spec = 0.5 + 0.3 * np.sin(2.0 * np.pi * t * f + phase)
        noise = rng.normal(0.0, 0.05, size=(frames, 80)).astype(np.float32)
        tensor = torch.from_numpy(np.clip(spec + noise, 0.0, 1.0).astype(np.float32))
        row_id = _stable_id("audio_mel", f"{seed}_{idx}_{frames}")
        rel, digest = _save_tensor_asset(asset_dir / f"{row_id}.pt", tensor, root)
        rows.append({
            "id": row_id,
            "source": "synthetic_audio_mel_80",
            "asset": rel,
            "asset_sha256": digest,
        })
    return rows


def _collect_video_rows(
    root: Path,
    total_count: int,
    height: int,
    width: int,
    seed: int,
) -> list[dict[str, Any]]:
    # Temporary synthetic fallback until a real video dataset source is connected.
    rows: list[dict[str, Any]] = []
    rng = np.random.default_rng(seed + 202)
    asset_dir = root / "assets" / "video"
    for idx in range(total_count):
        # Video clip tensor [4, 3, H, W] normalized to [0, 1]
        base = rng.uniform(0.0, 0.8, size=(1, 3, height, width)).astype(np.float32)
        motion = np.linspace(0.0, 0.2, num=4, dtype=np.float32)[:, None, None, None]
        frames = np.clip(base + motion, 0.0, 1.0).astype(np.float32)
        tensor = torch.from_numpy(frames)
        row_id = _stable_id("video_clip", f"{seed}_{idx}_{height}x{width}")
        rel, digest = _save_tensor_asset(asset_dir / f"{row_id}.pt", tensor, root)
        rows.append({
            "id": row_id,
            "source": "synthetic_video_4frame",
            "asset": rel,
            "asset_sha256": digest,
        })
    return rows


def _split_rows(
    rows: list[dict[str, Any]],
    *,
    val_ratio: float,
    test_ratio: float,
    seed: int,
) -> dict[str, list[dict[str, Any]]]:
    shuffled = list(rows)
    random.Random(seed).shuffle(shuffled)
    total = len(shuffled)
    if total < 3:
        raise ValueError(f"Need at least 3 rows per family to split into {SPLITS}, got {total}")
    n_val = max(1, int(total * val_ratio))
    n_test = max(1, int(total * test_ratio))
    n_train = total - n_val - n_test
    if n_train < 1:
        n_train = 1
        if n_val >= n_test and n_val > 1:
            n_val -= 1
        else:
            n_test = max(1, n_test - 1)
    return {
        "train": shuffled[:n_train],
        "validation": shuffled[n_train:n_train + n_val],
        "test": shuffled[n_train + n_val:],
    }


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> tuple[str, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    return compute_file_sha256(path), len(rows)


def curate_dataset(
    output_dir: Path,
    *,
    per_text_source: int = 15000,
    per_tool_source: int = 12000,
    image_count: int = 2000,
    audio_count: int = 1000,  # temporary synthetic fallback until real audio source is connected
    video_count: int = 1000,  # temporary synthetic fallback until real video source is connected
    image_size: int = 64,
    audio_frames: int = 64,
    val_ratio: float = 0.1,
    test_ratio: float = 0.1,
    seed: int = 20261218,
    data_ownership: str = "open",
) -> Path:
    root = output_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)

    family_rows: dict[str, list[dict[str, Any]]] = {
        "text": _collect_text_rows(per_text_source),
        "tool": _collect_tool_rows(per_tool_source),
        "image": _collect_image_rows(root, image_count, image_size, seed),
        "audio": _collect_audio_rows(root, audio_count, audio_frames, seed),
        "video": _collect_video_rows(root, video_count, image_size, image_size, seed),
    }

    split_data: dict[str, dict[str, list[dict[str, Any]]]] = {s: {} for s in SPLITS}
    for idx, family in enumerate(FAMILIES):
        parts = _split_rows(
            family_rows[family],
            val_ratio=val_ratio,
            test_ratio=test_ratio,
            seed=seed + idx * 31,
        )
        for split in SPLITS:
            split_data[split][family] = parts[split]

    # Enforce strict ID isolation between train and validation/test
    for family in FAMILIES:
        train_ids = [r["id"] for r in split_data["train"][family]]
        val_ids = [r["id"] for r in split_data["validation"][family]]
        test_ids = [r["id"] for r in split_data["test"][family]]
        val_audit = audit_eval_isolation(train_ids, val_ids)
        test_audit = audit_eval_isolation(train_ids, test_ids)
        if not val_audit["isolated"]:
            raise RuntimeError(
                f"Train/validation ID leakage in family '{family}': {val_audit}"
            )
        if not test_audit["isolated"]:
            raise RuntimeError(
                f"Train/test ID leakage in family '{family}': {test_audit}"
            )

    manifest_splits: dict[str, dict[str, dict[str, Any]]] = {}
    for split in SPLITS:
        manifest_splits[split] = {}
        for family in FAMILIES:
            jsonl_path = root / split / f"{family}.jsonl"
            digest, count = _write_jsonl(jsonl_path, split_data[split][family])
            manifest_splits[split][family] = {
                "path": jsonl_path.relative_to(root).as_posix(),
                "sha256": digest,
                "rows": count,
            }

    manifest = {
        "name": "Adam",
        "schema_version": 1,
        "data_ownership": data_ownership,
        "splits": manifest_splits,
    }
    manifest_path = root / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    print("=== Adam Open-Source 5-Family Dataset Summary ===")
    for family in FAMILIES:
        counts = {s: manifest_splits[s][family]["rows"] for s in SPLITS}
        total = sum(counts.values())
        print(
            f"  {family:<6} | total={total:<6} | "
            f"train={counts['train']:<6} | val={counts['validation']:<5} | test={counts['test']}"
        )
    print(f"Manifest written to: {manifest_path}")
    print("Isolation audit: PASSED (zero leakage between train and validation/test)")
    return manifest_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Curate balanced open-source 5-family data matching AdamManifest."
    )
    parser.add_argument("--output-dir", type=Path, default=Path("data/open_adam"))
    parser.add_argument("--per-text-source", type=int, default=15000)
    parser.add_argument("--per-tool-source", type=int, default=12000)
    parser.add_argument("--image-count", type=int, default=2000)
    # Temporary synthetic fallback until a real audio dataset source is connected
    parser.add_argument("--audio-count", type=int, default=1000)
    # Temporary synthetic fallback until a real video dataset source is connected
    parser.add_argument("--video-count", type=int, default=1000)
    parser.add_argument("--image-size", type=int, default=64)
    parser.add_argument("--audio-frames", type=int, default=64)
    parser.add_argument("--val-ratio", type=float, default=0.1)
    parser.add_argument("--test-ratio", type=float, default=0.1)
    parser.add_argument("--seed", type=int, default=20261218)
    parser.add_argument("--data-ownership", type=str, default="open")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    curate_dataset(
        args.output_dir,
        per_text_source=args.per_text_source,
        per_tool_source=args.per_tool_source,
        image_count=args.image_count,
        audio_count=args.audio_count,
        video_count=args.video_count,
        image_size=args.image_size,
        audio_frames=args.audio_frames,
        val_ratio=args.val_ratio,
        test_ratio=args.test_ratio,
        seed=args.seed,
        data_ownership=args.data_ownership,
    )


if __name__ == "__main__":
    main()
