"""Isolated multi-format runtime media export for Adam (zero OneCore imports).

Supports:
- Images: PNG, JPEG/JPG, WebP with custom target (width, height) resizing.
- Audio: Variable-length 24 kHz log-mel -> playable 16-bit PCM WAV (Griffin-Lim).
- Video: Variable-length frames -> MP4 / WebM with configurable fps and size.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any

import numpy as np
import torch


def _tensor_to_uint8_rgb(data: torch.Tensor | np.ndarray) -> np.ndarray:
    arr = data.detach().float().cpu().numpy() if isinstance(data, torch.Tensor) else np.asarray(data, dtype=np.float32)
    while arr.ndim > 3:
        arr = arr[0]
    if arr.ndim == 3 and arr.shape[0] in (1, 3, 4) and arr.shape[-1] not in (1, 3, 4):
        arr = np.transpose(arr, (1, 2, 0))
    if arr.ndim == 2:
        arr = np.stack([arr, arr, arr], axis=-1)
    if arr.ndim == 3 and arr.shape[-1] == 1:
        arr = np.repeat(arr, 3, axis=-1)
    if arr.ndim == 3 and arr.shape[-1] > 3:
        arr = arr[..., :3]
    amin, amax = float(arr.min()), float(arr.max())
    if 0.0 <= amin and amax <= 1.0:
        return np.clip(arr * 255.0, 0, 255).astype(np.uint8)
    span = amax - amin if amax > amin else 1.0
    return np.clip((arr - amin) / span * 255.0, 0, 255).astype(np.uint8)


def export_image(
    image: torch.Tensor | np.ndarray,
    output_path: str | Path,
    *,
    fmt: str | None = None,
    size: tuple[int, int] | None = None,
    quality: int = 92,
) -> dict[str, Any]:
    from PIL import Image

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    chosen = (fmt or out.suffix.lstrip(".") or "png").strip().lower()
    if chosen == "jpg":
        chosen = "jpeg"
    if chosen not in ("png", "jpeg", "webp"):
        raise ValueError(f"Unsupported image format: {chosen!r} (allowed: png, jpeg, webp)")
    rgb = _tensor_to_uint8_rgb(image)
    pil_img = Image.fromarray(rgb, mode="RGB")
    if size is not None:
        w, h = int(size[0]), int(size[1])
        if w <= 0 or h <= 0:
            raise ValueError("Target image size (width, height) must be positive integers.")
        pil_img = pil_img.resize((w, h), resample=Image.Resampling.LANCZOS)
    save_kwargs: dict[str, Any] = {"quality": int(max(1, min(100, quality)))} if chosen in ("jpeg", "webp") else {}
    pil_img.save(out, format=chosen.upper(), **save_kwargs)
    return {"ok": True, "path": str(out), "format": chosen, "width": pil_img.width, "height": pil_img.height, "bytes": out.stat().st_size}


def _build_mel_filterbank(sample_rate: int, n_fft: int, n_mels: int) -> np.ndarray:
    n_freqs = n_fft // 2 + 1
    def _hz_to_mel(hz: float) -> float:
        return float(2595.0 * np.log10(1.0 + hz / 700.0))
    def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
        return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)
    mels = np.linspace(_hz_to_mel(0.0), _hz_to_mel(sample_rate / 2.0), n_mels + 2)
    bins = np.floor((n_fft + 1) * _mel_to_hz(mels) / sample_rate).astype(int)
    fb = np.zeros((n_mels, n_freqs), dtype=np.float32)
    for i in range(n_mels):
        l, c, r = bins[i], bins[i + 1], bins[i + 2]
        if c > l:
            fb[i, l:c] = (np.arange(l, c) - l) / float(c - l)
        if r > c:
            fb[i, c:r] = (r - np.arange(c, r)) / float(r - c)
    return fb


def mel_to_waveform(
    mel: torch.Tensor | np.ndarray,
    *,
    sample_rate: int = 24000,
    n_fft: int = 400,
    hop_length: int = 160,
    n_iter: int = 24,
) -> np.ndarray:
    arr = mel.detach().float().cpu().numpy() if isinstance(mel, torch.Tensor) else np.asarray(mel, dtype=np.float32)
    while arr.ndim > 2:
        arr = arr[0]
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D mel [T, n_mels], got shape {arr.shape}")
    power = np.exp(np.clip(arr, -12.0, 12.0))
    pinv = np.linalg.pinv(_build_mel_filterbank(sample_rate, n_fft, arr.shape[1])).astype(np.float32)
    mag = np.maximum(power @ pinv.T, 1e-6).T
    rng = np.random.default_rng(0)
    spec = mag * np.exp(2j * np.pi * rng.random(mag.shape))
    window = torch.hann_window(n_fft)
    for _ in range(max(1, n_iter)):
        wav_t = torch.istft(torch.from_numpy(spec.astype(np.complex64)), n_fft=n_fft, hop_length=hop_length, window=window)
        rebuilt = torch.stft(wav_t, n_fft=n_fft, hop_length=hop_length, window=window, return_complex=True).numpy()
        t_min = min(mag.shape[1], rebuilt.shape[1])
        spec = mag[:, :t_min] * (rebuilt[:, :t_min] / np.maximum(np.abs(rebuilt[:, :t_min]), 1e-8))
    wav_np = torch.istft(torch.from_numpy(spec.astype(np.complex64)), n_fft=n_fft, hop_length=hop_length, window=window).numpy().astype(np.float32)
    peak = float(np.max(np.abs(wav_np))) if wav_np.size else 0.0
    return np.clip(wav_np / peak * 0.95, -1.0, 1.0) if peak > 1e-6 else wav_np


def export_audio_wav(
    data: torch.Tensor | np.ndarray,
    output_path: str | Path,
    *,
    sample_rate: int = 24000,
    is_mel: bool = False,
    n_fft: int = 400,
    hop_length: int = 160,
    n_iter: int = 24,
) -> dict[str, Any]:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if is_mel:
        wav = mel_to_waveform(data, sample_rate=sample_rate, n_fft=n_fft, hop_length=hop_length, n_iter=n_iter)
    else:
        wav = data.detach().float().cpu().numpy() if isinstance(data, torch.Tensor) else np.asarray(data, dtype=np.float32)
        wav = np.squeeze(wav)
        if wav.ndim > 1:
            wav = wav.mean(axis=0)
        wav = np.clip(wav, -1.0, 1.0)
    pcm = (wav * 32767.0).astype(np.int16)
    with wave.open(str(out), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm.tobytes())
    return {"ok": True, "path": str(out), "format": "wav", "sample_rate": int(sample_rate), "samples": int(len(pcm)), "duration_sec": round(len(pcm) / float(sample_rate), 4), "bytes": out.stat().st_size}


def export_video(
    frames: torch.Tensor | np.ndarray | list[torch.Tensor | np.ndarray],
    output_path: str | Path,
    *,
    fps: int = 24,
    size: tuple[int, int] | None = None,
) -> dict[str, Any]:
    from PIL import Image

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fmt = out.suffix.lstrip(".").lower() or "mp4"
    if fmt not in ("mp4", "webm"):
        raise ValueError(f"Unsupported video format: {fmt!r} (allowed: mp4, webm)")
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin is None:
        raise RuntimeError("ffmpeg is required on the host runtime to encode MP4/WebM video.")
    if isinstance(frames, (torch.Tensor, np.ndarray)):
        arr = frames.detach().float().cpu().numpy() if isinstance(frames, torch.Tensor) else np.asarray(frames, dtype=np.float32)
        if arr.ndim == 5:
            arr = arr[0]
        frame_list = [arr[i] for i in range(arr.shape[0])]
    else:
        frame_list = list(frames)
    if not frame_list:
        raise ValueError("Cannot export empty frame sequence.")
    with tempfile.TemporaryDirectory(prefix="adam_vid_") as tmpdir:
        tmp = Path(tmpdir)
        for idx, frame in enumerate(frame_list):
            pil_img = Image.fromarray(_tensor_to_uint8_rgb(frame), mode="RGB")
            if size is not None:
                pil_img = pil_img.resize((int(size[0]), int(size[1])), resample=Image.Resampling.LANCZOS)
            pil_img.save(tmp / f"frame_{idx:05d}.png", format="PNG")
            if idx == 0:
                w, h = pil_img.width, pil_img.height
        codec = "libx264" if fmt == "mp4" else "libvpx-vp9"
        subprocess.check_call([ffmpeg_bin, "-y", "-framerate", str(max(1, int(fps))), "-i", str(tmp / "frame_%05d.png"), "-c:v", codec, "-pix_fmt", "yuv420p", str(out)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True, "path": str(out), "format": fmt, "fps": int(fps), "frame_count": len(frame_list), "width": w, "height": h, "duration_sec": round(len(frame_list) / float(max(1, int(fps))), 4), "bytes": out.stat().st_size}
