"""Balanced open-source five-family data curator matching AdamManifest.

Downloads open-source datasets via Hugging Face ``datasets`` including real
multilingual speech (``google/fleurs`` across ``ar_eg``, ``en_us``, ``tr_tr``, ``fr_fr``, ``es_419``, ``de_de``
with ``tunis-ai/arabic_speech_corpus`` fallback), real images (``zh-plus/tiny-imagenet``
with ``uoft-cs/cifar100`` fallback), and real video (``syCen/Videos4CameraBench``).
Raises ``RuntimeError`` when real data is unavailable (no synthetic fallbacks).
Writes isolated ``train`` / ``validation`` / ``test`` JSONL splits
plus SHA-256-verified ``.pt`` assets, and emits a ``manifest.json`` compatible
with ``AdamManifest``.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import random
import tempfile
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
    ("NousResearch/hermes-function-calling-v1", None, "train"),
)

IMAGE_DATASET: tuple[str, str | None, str] = ("zh-plus/tiny-imagenet", None, "train")
IMAGE_FALLBACK_DATASET: tuple[str, str | None, str] = ("uoft-cs/cifar100", None, "train")

AUDIO_DATASETS: tuple[tuple[str, str | None, str], ...] = (
    ("google/fleurs", "ar_eg", "train"),
    ("google/fleurs", "en_us", "train"),
    ("google/fleurs", "tr_tr", "train"),
    ("google/fleurs", "fr_fr", "train"),
    ("google/fleurs", "es_419", "train"),
    ("google/fleurs", "de_de", "train"),
)
AUDIO_FALLBACK_DATASET: tuple[str, str | None, str] = ("tunis-ai/arabic_speech_corpus", None, "train")

VIDEO_DATASET: tuple[str, str | None, str] = ("syCen/Videos4CameraBench", None, "train")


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


def _audio_waveform(audio_obj: Any) -> tuple[np.ndarray, int]:
    """(waveform, sample rate) from a dataset's audio cell: raw {"bytes"|"path"} (decode=False) or an already decoded {"array"} dict."""
    if not isinstance(audio_obj, dict):
        raise ValueError(f"Unsupported audio object type: {type(audio_obj).__name__}")
    if audio_obj.get("array") is not None:
        return np.asarray(audio_obj["array"], dtype=np.float32), int(audio_obj.get("sampling_rate") or 16000)
    audio_obj = _local_media(audio_obj)
    source = io.BytesIO(audio_obj["bytes"]) if audio_obj.get("bytes") else audio_obj.get("path")
    if not source:
        raise ValueError("Missing audio array, bytes and path in row")
    import soundfile

    waveform, sample_rate = soundfile.read(source, dtype="float32", always_2d=False)
    return np.asarray(waveform, dtype=np.float32), int(sample_rate)


def _undecoded(ds: Any, column: str) -> Any:
    """datasets>=4 decodes audio and video into torchcodec objects (or fails without torchcodec): ask for the raw bytes instead."""
    decode = getattr(ds, "decode", None)
    if callable(decode):                               # streaming sets: cast_column(decode=False) still decodes there
        return decode(False)
    from datasets import Audio, Video

    try:
        return ds.cast_column(column, Audio(decode=False) if column == "audio" else Video(decode=False))
    except (KeyError, ValueError):                     # no such column in this dataset: its rows are read as they are
        return ds


def _local_media(media: Any) -> Any:
    """An undecoded streaming item may name a file on the Hub (hf://...) and carry no bytes: fetch them."""
    if isinstance(media, dict) and not media.get("bytes") and str(media.get("path") or "").startswith("hf://"):
        import fsspec

        with fsspec.open(media["path"], "rb") as handle:
            return {**media, "bytes": handle.read()}
    return media


def _load_hf_split(name: str, config: str | None, split: str, limit: int, raw_column: str = "") -> Iterable[dict[str, Any]]:
    from datasets import load_dataset

    if config:
        ds = load_dataset(name, config, split=split, streaming=True)
    else:
        ds = load_dataset(name, split=split, streaming=True)
    if raw_column:
        ds = _undecoded(ds, raw_column)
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
    del seed
    rows: list[dict[str, Any]] = []
    asset_dir = root / "assets" / "image"
    sources = (IMAGE_DATASET, IMAGE_FALLBACK_DATASET)
    errors: list[str] = []

    for name, config, split in sources:
        remaining = total_count - len(rows)
        if remaining <= 0:
            break
        prefix = "image_cifar100" if "cifar100" in name else "image_tiny_imagenet"
        try:
            for idx, item in enumerate(_load_hf_split(name, config, split, remaining)):
                img = item.get("image") or item.get("img")
                if img is None:
                    continue
                rgb = img.convert("RGB").resize((image_size, image_size))
                arr = np.asarray(rgb, dtype=np.float32) / 255.0
                tensor = torch.from_numpy(arr).permute(2, 0, 1).contiguous()
                tensor = torch.clamp(tensor, 0.0, 1.0)
                label = int(item.get("label", item.get("fine_label", -1)))
                row_id = _stable_id(prefix, f"{len(rows)}_{idx}_{label}")
                rel, digest = _save_tensor_asset(asset_dir / f"{row_id}.pt", tensor, root)
                rows.append({
                    "id": row_id,
                    "source": name,
                    "label": label,
                    "asset": rel,
                    "asset_sha256": digest,
                })
        except Exception as exc:
            err_msg = f"{name}: {exc}"
            errors.append(err_msg)
            print(f"[warn] image dataset failed ({err_msg})")

    if not rows:
        joined = "; ".join(errors) if errors else "no image rows returned"
        raise RuntimeError(f"Failed to collect real images from zh-plus/tiny-imagenet or uoft-cs/cifar100 ({joined})")
    return rows


def _hz_to_mel(hz: np.ndarray) -> np.ndarray:
    return 2595.0 * np.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _build_mel_filterbank(sample_rate: int, n_fft: int, n_mels: int = 80) -> np.ndarray:
    num_bins = n_fft // 2 + 1
    f_min = 0.0
    f_max = float(sample_rate) / 2.0
    mel_points = np.linspace(_hz_to_mel(np.array(f_min)), _hz_to_mel(np.array(f_max)), n_mels + 2)
    hz_points = _mel_to_hz(mel_points)
    bin_points = np.floor((n_fft + 1) * hz_points / float(sample_rate)).astype(np.int64)
    bin_points = np.clip(bin_points, 0, num_bins - 1)
    fb = np.zeros((n_mels, num_bins), dtype=np.float32)
    for m in range(1, n_mels + 1):
        left = int(bin_points[m - 1])
        center = int(bin_points[m])
        right = int(bin_points[m + 1])
        if center == left:
            center = min(left + 1, num_bins - 1)
        if right == center:
            right = min(center + 1, num_bins - 1)
        for k in range(left, center):
            fb[m - 1, k] = (k - left) / float(max(1, center - left))
        for k in range(center, right):
            fb[m - 1, k] = (right - k) / float(max(1, right - center))
    return fb


def _waveform_to_log_mel_80(
    waveform: np.ndarray,
    sample_rate: int,
    target_frames: int,
    n_fft: int = 400,
    hop_length: int = 160,
    n_mels: int = 80,
) -> torch.Tensor:
    wav = np.asarray(waveform, dtype=np.float32)
    if wav.ndim > 1:
        wav = np.mean(wav, axis=0 if wav.shape[0] <= wav.shape[-1] else -1)
    wav = np.nan_to_num(wav, nan=0.0, posinf=0.0, neginf=0.0)
    if wav.size < n_fft:
        wav = np.pad(wav, (0, n_fft - wav.size), mode="constant")

    log_mel: np.ndarray | None = None
    try:
        import torchaudio

        wav_t = torch.from_numpy(wav).unsqueeze(0)
        mel_transform = torchaudio.transforms.MelSpectrogram(
            sample_rate=sample_rate,
            n_fft=n_fft,
            hop_length=hop_length,
            n_mels=n_mels,
        )
        mel = mel_transform(wav_t).squeeze(0).transpose(0, 1)  # [T, 80]
        log_mel = torch.log(torch.clamp(mel, min=1e-6)).cpu().numpy().astype(np.float32)
    except Exception:
        # Pure numpy STFT + 80-bin mel filterbank fallback when torchaudio is absent
        window = np.hanning(n_fft).astype(np.float32)
        num_steps = 1 + max(0, (wav.size - n_fft) // hop_length)
        frames = np.empty((num_steps, n_fft), dtype=np.float32)
        for i in range(num_steps):
            start = i * hop_length
            frames[i] = wav[start:start + n_fft] * window
        spec = np.fft.rfft(frames, n=n_fft, axis=1)
        power = (np.abs(spec) ** 2).astype(np.float32)
        fb = _build_mel_filterbank(sample_rate, n_fft, n_mels=n_mels)
        mel = power @ fb.T  # [T, 80]
        log_mel = np.log(np.clip(mel, 1e-6, None)).astype(np.float32)

    if log_mel.shape[0] >= target_frames:
        log_mel = log_mel[:target_frames, :n_mels]
    else:
        pad_len = target_frames - log_mel.shape[0]
        log_mel = np.pad(log_mel, ((0, pad_len), (0, 0)), mode="constant", constant_values=float(log_mel.min()))

    min_val = float(log_mel.min())
    max_val = float(log_mel.max())
    if max_val > min_val:
        log_mel = (log_mel - min_val) / (max_val - min_val)
    else:
        log_mel = np.zeros((target_frames, n_mels), dtype=np.float32)
    return torch.from_numpy(np.clip(log_mel, 0.0, 1.0).astype(np.float32))


def _collect_audio_rows(
    root: Path,
    total_count: int,
    frames: int,
    seed: int,
) -> tuple[list[dict[str, Any]], int, int]:
    del seed
    rows: list[dict[str, Any]] = []
    real_count = 0
    fallback_count = 0
    errors: list[str] = []
    asset_dir = root / "assets" / "audio"
    per_lang = max(1, (total_count + len(AUDIO_DATASETS) - 1) // len(AUDIO_DATASETS))

    for name, config, split in AUDIO_DATASETS:
        if len(rows) >= total_count:
            break
        remaining = total_count - len(rows)
        limit = min(per_lang, remaining)
        try:
            for idx, item in enumerate(_load_hf_split(name, config, split, limit, raw_column="audio")):
                try:
                    wav_arr, sample_rate = _audio_waveform(item.get("audio"))
                    tensor = _waveform_to_log_mel_80(wav_arr, sample_rate, frames)
                    row_uid = str(item.get("id") or f"{config}_{idx}_{sample_rate}")
                    row_id = _stable_id(f"audio_fleurs_{config}", row_uid)
                    rel, digest = _save_tensor_asset(asset_dir / f"{row_id}.pt", tensor, root)
                    rows.append({
                        "id": row_id,
                        "source": f"{name}:{config}",
                        "language": config,
                        "sample_rate": sample_rate,
                        "transcription": str(item.get("transcription") or item.get("raw_transcription") or "").strip(),
                        "asset": rel,
                        "asset_sha256": digest,
                    })
                    real_count += 1
                except Exception as row_exc:
                    print(f"[warn] audio decode failed for {name}:{config}[{idx}]: {row_exc}")
        except Exception as exc:
            err_msg = f"{name}:{config}: {exc}"
            errors.append(err_msg)
            print(f"[warn] real audio dataset failed ({err_msg})")

    if len(rows) < total_count:
        fb_name, fb_config, fb_split = AUDIO_FALLBACK_DATASET
        remaining = total_count - len(rows)
        try:
            for idx, item in enumerate(_load_hf_split(fb_name, fb_config, fb_split, remaining, raw_column="audio")):
                try:
                    wav_arr, sample_rate = _audio_waveform(item.get("audio"))
                    tensor = _waveform_to_log_mel_80(wav_arr, sample_rate, frames)
                    row_uid = str(item.get("id") or f"ar_fb_{idx}_{sample_rate}")
                    row_id = _stable_id("audio_arabic_speech_corpus", row_uid)
                    rel, digest = _save_tensor_asset(asset_dir / f"{row_id}.pt", tensor, root)
                    rows.append({
                        "id": row_id,
                        "source": fb_name,
                        "language": "ar",
                        "sample_rate": sample_rate,
                        "transcription": str(item.get("transcription") or item.get("text") or "").strip(),
                        "asset": rel,
                        "asset_sha256": digest,
                    })
                    real_count += 1
                except Exception as row_exc:
                    print(f"[warn] audio decode failed for {fb_name}[{idx}]: {row_exc}")
        except Exception as exc:
            err_msg = f"{fb_name}: {exc}"
            errors.append(err_msg)
            print(f"[warn] fallback audio dataset failed ({err_msg})")

    if not rows:
        joined = "; ".join(errors) if errors else "no audio rows returned"
        raise RuntimeError(f"Failed to collect real audio from google/fleurs or tunis-ai/arabic_speech_corpus ({joined})")
    return rows, real_count, fallback_count


def _resize_rgb_frame(frame: np.ndarray, height: int, width: int) -> np.ndarray:
    arr = np.asarray(frame)
    if arr.ndim == 2:
        arr = np.stack([arr] * 3, axis=-1)
    if arr.shape[-1] > 3:
        arr = arr[..., :3]
    try:
        import cv2

        resized = cv2.resize(arr, (width, height), interpolation=cv2.INTER_LINEAR)
    except Exception:
        from PIL import Image

        pil_img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8)).convert("RGB")
        resized = np.asarray(pil_img.resize((width, height)), dtype=np.uint8)
    out = np.asarray(resized, dtype=np.float32)
    if out.max() > 1.0:
        out = out / 255.0
    return np.clip(out, 0.0, 1.0)


def _decode_video_4frames(video_obj: Any, height: int, width: int) -> torch.Tensor:
    if video_obj is None:
        raise ValueError("Video object is None")
    video_obj = _local_media(video_obj)

    # Handle direct frame sequence or ndarray [T, H, W, C]
    if isinstance(video_obj, np.ndarray) and video_obj.ndim == 4 and video_obj.shape[0] > 0:
        idxs = np.linspace(0, video_obj.shape[0] - 1, num=4, dtype=np.int64)
        frames = [_resize_rgb_frame(video_obj[i], height, width) for i in idxs]
        tensor = torch.from_numpy(np.stack(frames, axis=0)).permute(0, 3, 1, 2).contiguous()
        return torch.clamp(tensor, 0.0, 1.0)

    # Handle decord/torchcodec style reader objects directly
    if hasattr(video_obj, "get_batch") and hasattr(video_obj, "__len__"):
        total = len(video_obj)
        if total > 0:
            idxs = np.linspace(0, total - 1, num=4, dtype=np.int64).tolist()
            batch = video_obj.get_batch(idxs)
            arr = batch.asnumpy() if hasattr(batch, "asnumpy") else np.asarray(batch)
            if arr.ndim == 4 and arr.shape[1] == 3 and arr.shape[-1] != 3:
                arr = np.transpose(arr, (0, 2, 3, 1))
            frames = [_resize_rgb_frame(arr[i], height, width) for i in range(4)]
            tensor = torch.from_numpy(np.stack(frames, axis=0)).permute(0, 3, 1, 2).contiguous()
            return torch.clamp(tensor, 0.0, 1.0)

    temp_path: Path | None = None
    video_path: str | None = None
    if isinstance(video_obj, dict):
        if video_obj.get("bytes"):
            with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
                tmp.write(video_obj["bytes"])
                temp_path = Path(tmp.name)
                video_path = str(temp_path)
        elif video_obj.get("path"):
            video_path = str(video_obj["path"])
    elif isinstance(video_obj, (bytes, bytearray)):
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
            tmp.write(bytes(video_obj))
            temp_path = Path(tmp.name)
            video_path = str(temp_path)
    elif isinstance(video_obj, (str, Path)):
        video_path = str(video_obj)

    if not video_path:
        raise ValueError(f"Unsupported video object type: {type(video_obj).__name__}")

    errors: list[str] = []
    try:
        # 1. Try decord
        try:
            import decord

            vr = decord.VideoReader(video_path)
            if len(vr) > 0:
                idxs = np.linspace(0, len(vr) - 1, num=4, dtype=np.int64).tolist()
                batch = vr.get_batch(idxs).asnumpy()
                frames = [_resize_rgb_frame(batch[i], height, width) for i in range(4)]
                tensor = torch.from_numpy(np.stack(frames, axis=0)).permute(0, 3, 1, 2).contiguous()
                return torch.clamp(tensor, 0.0, 1.0)
        except Exception as exc:
            errors.append(f"decord: {exc}")

        # 2. Try OpenCV (cv2)
        try:
            import cv2

            cap = cv2.VideoCapture(video_path)
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            decoded: list[np.ndarray] = []
            if total >= 4:
                idxs = np.linspace(0, total - 1, num=4, dtype=np.int64).tolist()
                for frame_idx in idxs:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, int(frame_idx))
                    ok, bgr = cap.read()
                    if ok and bgr is not None:
                        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                        decoded.append(_resize_rgb_frame(rgb, height, width))
            else:
                while len(decoded) < 4:
                    ok, bgr = cap.read()
                    if not ok or bgr is None:
                        break
                    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                    decoded.append(_resize_rgb_frame(rgb, height, width))
            cap.release()
            if decoded:
                while len(decoded) < 4:
                    decoded.append(decoded[-1])
                tensor = torch.from_numpy(np.stack(decoded[:4], axis=0)).permute(0, 3, 1, 2).contiguous()
                return torch.clamp(tensor, 0.0, 1.0)
            errors.append("cv2: no frames")
        except Exception as exc:
            errors.append(f"cv2: {exc}")

        # 3. Try torchvision.io.read_video
        try:
            from torchvision.io import read_video

            vframes, _, _ = read_video(video_path, pts_unit="sec")
            if vframes.shape[0] > 0:
                idxs = np.linspace(0, vframes.shape[0] - 1, num=4, dtype=np.int64).tolist()
                arr = vframes[idxs].cpu().numpy()
                frames = [_resize_rgb_frame(arr[i], height, width) for i in range(4)]
                tensor = torch.from_numpy(np.stack(frames, axis=0)).permute(0, 3, 1, 2).contiguous()
                return torch.clamp(tensor, 0.0, 1.0)
        except Exception as exc:
            errors.append(f"torchvision: {exc}")

        # 4. Try PyAV (av)
        try:
            import av

            container = av.open(video_path)
            raw_frames: list[np.ndarray] = []
            for frame in container.decode(video=0):
                raw_frames.append(frame.to_ndarray(format="rgb24"))
                if len(raw_frames) >= 16:
                    break
            container.close()
            if raw_frames:
                idxs = np.linspace(0, len(raw_frames) - 1, num=4, dtype=np.int64).tolist()
                frames = [_resize_rgb_frame(raw_frames[i], height, width) for i in idxs]
                tensor = torch.from_numpy(np.stack(frames, axis=0)).permute(0, 3, 1, 2).contiguous()
                return torch.clamp(tensor, 0.0, 1.0)
        except Exception as exc:
            errors.append(f"av: {exc}")

        joined_errors = "; ".join(errors) if errors else "no backend returned frames"
        raise RuntimeError(f"Failed to decode video ({joined_errors})")
    finally:
        if temp_path is not None and temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


def _collect_video_rows(
    root: Path,
    total_count: int,
    height: int,
    width: int,
    seed: int,
) -> tuple[list[dict[str, Any]], int, int]:
    del seed
    rows: list[dict[str, Any]] = []
    real_count = 0
    fallback_count = 0
    errors: list[str] = []
    asset_dir = root / "assets" / "video"
    name, config, split = VIDEO_DATASET

    try:
        for idx, item in enumerate(_load_hf_split(name, config, split, total_count, raw_column="video")):
            try:
                video_obj = item.get("video")
                if video_obj is None:
                    video_obj = item.get("url") or item.get("video_path") or item.get("path")
                tensor = _decode_video_4frames(video_obj, height, width)
                row_uid = str(item.get("id") or item.get("video_id") or f"{idx}_{height}x{width}")
                row_id = _stable_id("video_cam_bench", row_uid)
                rel, digest = _save_tensor_asset(asset_dir / f"{row_id}.pt", tensor, root)
                rows.append({
                    "id": row_id,
                    "source": name,
                    "asset": rel,
                    "asset_sha256": digest,
                })
                real_count += 1
            except Exception as row_exc:
                print(f"[warn] video decode failed for {name}[{idx}]: {row_exc}")
    except Exception as exc:
        err_msg = f"{name}: {exc}"
        errors.append(err_msg)
        print(f"[warn] real video dataset failed ({err_msg})")

    if not rows:
        joined = "; ".join(errors) if errors else "no video rows decoded"
        raise RuntimeError(f"Failed to collect real video from {name} ({joined})")
    return rows, real_count, fallback_count


def _unique_by_id(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per id, the latest one, in first-seen order."""
    return list({row["id"]: row for row in rows}.values())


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
    per_text_source: int = 30000,
    per_tool_source: int = 20000,
    image_count: int = 5000,
    audio_count: int = 3000,
    video_count: int = 2000,
    image_size: int = 64,
    audio_frames: int = 64,
    val_ratio: float = 0.1,
    test_ratio: float = 0.1,
    seed: int = 20261218,
    data_ownership: str = "open",
) -> Path:
    root = output_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)

    audio_rows, audio_real_count, audio_fallback_count = _collect_audio_rows(
        root, audio_count, audio_frames, seed
    )
    video_rows, video_real_count, video_fallback_count = _collect_video_rows(
        root, video_count, image_size, image_size, seed
    )

    family_rows: dict[str, list[dict[str, Any]]] = {
        "text": _collect_text_rows(per_text_source),
        "tool": _collect_tool_rows(per_tool_source),
        "image": _collect_image_rows(root, image_count, image_size, seed),
        "audio": audio_rows,
        "video": video_rows,
    }

    split_data: dict[str, dict[str, list[dict[str, Any]]]] = {s: {} for s in SPLITS}
    for idx, family in enumerate(FAMILIES):
        # Two rows with one id write one asset file and the LAST one wins on disk: keep that row, so its digest matches
        # (live 2026-12-29: the first row was kept and training stopped on "media asset digest mismatch").
        family_rows[family] = _unique_by_id(family_rows[family])
        parts = _split_rows(
            family_rows[family],
            val_ratio=val_ratio,
            test_ratio=test_ratio,
            seed=seed + idx * 31,
        )
        train_ids = {r["id"] for r in parts["train"]}
        parts["validation"] = [r for r in parts["validation"] if r["id"] not in train_ids]
        parts["test"] = [r for r in parts["test"] if r["id"] not in train_ids]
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
        "stats": {
            "audio_real_count": audio_real_count,
            "audio_fallback_count": audio_fallback_count,
            "video_real_count": video_real_count,
            "video_fallback_count": video_fallback_count,
        },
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
    print(
        f"  audio sources: audio_real_count={audio_real_count}, "
        f"audio_fallback_count={audio_fallback_count}"
    )
    print(
        f"  video sources: video_real_count={video_real_count}, "
        f"video_fallback_count={video_fallback_count}"
    )
    print(f"Manifest written to: {manifest_path}")
    print("Isolation audit: PASSED (zero leakage between train and validation/test)")
    return manifest_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Curate balanced open-source 5-family data matching AdamManifest."
    )
    parser.add_argument("--output-dir", type=Path, default=Path("data/open_adam"))
    parser.add_argument("--per-text-source", type=int, default=30000)
    parser.add_argument("--per-tool-source", type=int, default=20000)
    parser.add_argument("--image-count", type=int, default=5000)
    parser.add_argument("--audio-count", type=int, default=3000)
    parser.add_argument("--video-count", type=int, default=2000)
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
