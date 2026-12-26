"""Real weight-only INT8 (embedding + linear) and groupwise INT4 (linear) compression for OneCore V3.

Fixes the issue where torch.ao.quantization.quantize_dynamic({nn.Linear}) left
nn.Embedding and custom tensors in FP32 (leaving quantized_size_mb == fp32_size_mb).
Zero external dependencies beyond PyTorch stdlib.
"""
from __future__ import annotations

import io
import time
from dataclasses import dataclass
from typing import Dict, Any, Tuple

import torch
import torch.nn as nn


@dataclass
class QuantizedReport:
    fp32_size_mb: float
    quantized_size_mb: float
    compression_ratio: float
    mean_abs_error: float
    max_abs_error: float
    mode: str


def tensor_nbytes(t: torch.Tensor) -> int:
    return t.numel() * t.element_size()


def state_dict_size_mb(sd: Dict[str, Any]) -> float:
    buf = io.BytesIO()
    torch.save(sd, buf)
    return buf.tell() / (1024 * 1024)


def quantize_int8_per_row(weight: torch.Tensor) -> Dict[str, torch.Tensor]:
    """Symmetric per-row INT8 quantization for 2D weights (Embedding or Linear)."""
    w = weight.detach().to(torch.float32)
    max_abs = w.abs().amax(dim=-1, keepdim=True).clamp(min=1e-8)
    scale = (max_abs / 127.0).to(torch.float16)
    q = torch.round(w / scale.to(torch.float32)).clamp(-127, 127).to(torch.int8)
    return {"qweight": q, "scale": scale, "shape": torch.tensor(list(w.shape), dtype=torch.int64)}


def dequantize_int8_per_row(pack: Dict[str, torch.Tensor]) -> torch.Tensor:
    return pack["qweight"].to(torch.float32) * pack["scale"].to(torch.float32)


def quantize_int4_groupwise(weight: torch.Tensor, group_size: int = 128) -> Dict[str, torch.Tensor]:
    """Symmetric groupwise INT4 (packed 2 values per uint8 byte) for 2D weights."""
    w = weight.detach().to(torch.float32)
    rows, cols = w.shape
    pad = (group_size - (cols % group_size)) % group_size
    if pad:
        w = torch.nn.functional.pad(w, (0, pad))
    padded_cols = w.shape[1]
    wg = w.view(rows, padded_cols // group_size, group_size)
    max_abs = wg.abs().amax(dim=-1, keepdim=True).clamp(min=1e-8)
    scale = (max_abs / 7.0).to(torch.float16)
    q = torch.round(wg / scale.to(torch.float32)).clamp(-8, 7).to(torch.int8)
    q_u = (q + 8).to(torch.uint8).view(rows, padded_cols)
    # Pack two 4-bit nibbles per byte
    low = q_u[:, 0::2] & 0x0F
    high = (q_u[:, 1::2] & 0x0F) << 4
    packed = (low | high).contiguous()
    return {
        "packed": packed,
        "scale": scale.squeeze(-1),
        "orig_cols": torch.tensor(cols, dtype=torch.int64),
        "group_size": torch.tensor(group_size, dtype=torch.int64),
        "shape": torch.tensor([rows, cols], dtype=torch.int64),
    }


def dequantize_int4_groupwise(pack: Dict[str, torch.Tensor]) -> torch.Tensor:
    packed = pack["packed"]
    scale = pack["scale"].to(torch.float32)
    cols = int(pack["orig_cols"].item())
    group_size = int(pack["group_size"].item())
    rows = packed.shape[0]
    low = (packed & 0x0F).to(torch.int8) - 8
    high = ((packed >> 4) & 0x0F).to(torch.int8) - 8
    q = torch.stack([low, high], dim=-1).view(rows, -1)
    qg = q.view(rows, scale.shape[1], group_size).to(torch.float32)
    deq = (qg * scale.unsqueeze(-1)).view(rows, -1)
    return deq[:, :cols]


def compress_state_dict(
    state_dict: Dict[str, torch.Tensor],
    mode: str = "int8",
    group_size: int = 128,
) -> Tuple[Dict[str, Any], QuantizedReport]:
    """Compress all 2D weight matrices (including Embeddings & Linear) in a state_dict."""
    if mode not in {"int8", "int4"}:
        raise ValueError(f"Unsupported mode: {mode}")

    fp32_mb = state_dict_size_mb(state_dict)
    compressed: Dict[str, Any] = {"__format__": f"onecore_v3_{mode}_v1", "tensors": {}}
    total_abs_err = 0.0
    total_elems = 0
    max_err = 0.0

    for name, tensor in state_dict.items():
        if isinstance(tensor, torch.Tensor) and tensor.is_floating_point() and tensor.ndim == 2 and tensor.numel() >= 1024:
            if mode == "int8":
                pack = quantize_int8_per_row(tensor)
                deq = dequantize_int8_per_row(pack)
                compressed["tensors"][name] = {"__q__": "int8", **pack}
            else:
                pack = quantize_int4_groupwise(tensor, group_size=group_size)
                deq = dequantize_int4_groupwise(pack)
                compressed["tensors"][name] = {"__q__": "int4", **pack}
            diff = (tensor.detach().to(torch.float32) - deq).abs()
            total_abs_err += float(diff.sum().item())
            total_elems += tensor.numel()
            max_err = max(max_err, float(diff.max().item()))
        elif isinstance(tensor, torch.Tensor) and tensor.is_floating_point():
            compressed["tensors"][name] = tensor.detach().to(torch.float16)
        else:
            compressed["tensors"][name] = tensor

    q_mb = state_dict_size_mb(compressed)
    ratio = fp32_mb / max(q_mb, 1e-8)
    mean_err = total_abs_err / max(total_elems, 1)
    return compressed, QuantizedReport(
        fp32_size_mb=round(fp32_mb, 4),
        quantized_size_mb=round(q_mb, 4),
        compression_ratio=round(ratio, 3),
        mean_abs_error=round(mean_err, 6),
        max_abs_error=round(max_err, 6),
        mode=mode,
    )


def decompress_state_dict(compressed: Dict[str, Any]) -> Dict[str, torch.Tensor]:
    """Restore a compressed OneCore V3 state_dict back to float32 tensors."""
    out: Dict[str, torch.Tensor] = {}
    for name, item in compressed["tensors"].items():
        if isinstance(item, dict) and item.get("__q__") == "int8":
            out[name] = dequantize_int8_per_row(item)
        elif isinstance(item, dict) and item.get("__q__") == "int4":
            out[name] = dequantize_int4_groupwise(item)
        elif isinstance(item, torch.Tensor) and item.dtype == torch.float16:
            out[name] = item.to(torch.float32)
        else:
            out[name] = item
    return out
