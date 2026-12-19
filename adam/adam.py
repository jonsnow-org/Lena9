"""Adam: unified 307M-class multimodal cognitive model and agent runtime.

The module is source-only. Importing it never starts training, launches a
sandbox, opens a browser, or performs network activity.
"""
from __future__ import annotations

import ast
import copy
import csv
import hashlib
import json
import math
import operator
import os
import random
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.checkpoint import checkpoint

# ---------------------------------------------------------------------------
# Stable utilities and safety boundaries
# ---------------------------------------------------------------------------

BLOCKED_TERMS = (
    "reveal private", "steal credentials", "forge identity", "evade law enforcement",
    "build malware", "deploy ransomware", "harm a person", "kill a person", "اكشف بيانات خاصة", "اسرق بيانات الدخول", "انتحال هوية", "تجاوز القانون",
    "صنع برمجيات خبيثة", "برمجية فدية", "ايذاء شخص", "قتل شخص",
)
SPECIAL_TOKENS = {
    "PAD": 0, "BOS": 1, "EOS": 2, "MASK": 3,
    "IMAGE_START": 4, "IMAGE_END": 5, "AUDIO_START": 6, "AUDIO_END": 7,
    "VIDEO_START": 8, "VIDEO_FRAME": 9, "VIDEO_END": 10,
    "TOOL_START": 11, "TOOL_END": 12, "TURN_START": 13, "TURN_END": 14,
    "TEXT_START": 15, "ANSWER_START": 16, "NO_ANSWER": 17,
    "MOTION_START": 18, "MOTION_END": 19,
}
_ALLOWED_BIN_OPS: dict[type[ast.AST], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_ALLOWED_UNARY_OPS: dict[type[ast.AST], Callable[[Any], Any]] = {
    ast.UAdd: operator.pos, ast.USub: operator.neg,
}


def stable_hash_seed(value: str) -> int:
    return int.from_bytes(hashlib.sha256(str(value).encode("utf-8", "replace")).digest()[:4], "big")


def _sha256_file(path: str | Path, chunk_size: int = 1024 * 1024) -> str:
    """Hash a file incrementally so large checkpoints never need to fit in RAM."""
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_math_eval(expression: str) -> int | float:
    """Bounded arithmetic parser. It never evaluates Python code."""
    if not isinstance(expression, str) or not expression.strip() or len(expression) > 256:
        raise ValueError("expression must be 1..256 characters")
    tree = ast.parse(expression, mode="eval")
    if sum(1 for _ in ast.walk(tree)) > 64:
        raise ValueError("expression is too complex")

    def visit(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            result = float(node.value)
        elif isinstance(node, ast.UnaryOp) and type(node.op) in _ALLOWED_UNARY_OPS:
            result = float(_ALLOWED_UNARY_OPS[type(node.op)](visit(node.operand)))
        elif isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_BIN_OPS:
            left, right = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Pow) and (abs(right) > 32 or abs(left) > 1e12):
                raise ValueError("power operation exceeds safety limits")
            result = float(_ALLOWED_BIN_OPS[type(node.op)](left, right))
        else:
            raise ValueError(f"unsupported expression element: {type(node).__name__}")
        if not math.isfinite(result) or abs(result) > 1e18:
            raise ValueError("result is outside the supported numeric range")
        return result

    result = visit(tree)
    return int(result) if result.is_integer() else result

def _flatten_safety_text(value: Any) -> str:
    if isinstance(value, Mapping):
        return " ".join(_flatten_safety_text(k) + " " + _flatten_safety_text(v) for k, v in value.items())
    if isinstance(value, (list, tuple, set)):
        return " ".join(_flatten_safety_text(v) for v in value)
    return str(value)
    
def safety_check(value: Any) -> dict[str, Any]:
    text =_flatten_safety_text(value).casefold()
    for term in BLOCKED_TERMS:
        if term in text:
            return {"allowed": False, "veto": True, "matched": term}
    return {"allowed": True, "veto": False, "matched": None}


# ---------------------------------------------------------------------------
# Canonical model configuration: ~307.6M trainable parameters
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AdamConfig:
    dim: int = 1024
    layers: int = 10                         # one language stack + one vision stack
    vocab: int = 42256                       # text + image + audio + motion + control IDs
    text_vocab: int = 41208
    vision_codes: int = 512
    audio_codes: int = 256
    motion_codes: int = 256
    special_tokens: int = 24
    attention_heads: int = 16
    kv_heads: int = 4                         # grouped-query attention
    ffn_dim: int = 3232
    context_window: int = 32768
    attention_window: int = 4096
    patch: int = 16
    pano_h: int = 256
    pano_w: int = 512
    audio_bins: int = 80
    audio_group_frames: int = 4
    diffusion_steps: int = 20
    traj_len: int = 4
    latent_slots: int = 16
    ema_momentum: float = 0.996
    audio_sample_rate: int = 24000
    max_video_frames: int = 4
    gradient_checkpointing: bool = True

    def __post_init__(self) -> None:
        if min(self.dim, self.layers, self.vocab, self.attention_heads, self.kv_heads,
               self.ffn_dim, self.context_window, self.attention_window, self.patch) < 1:
            raise ValueError("all model dimensions must be positive")
        if self.dim % self.attention_heads or self.attention_heads % self.kv_heads:
            raise ValueError("dim must divide by query heads and query heads by KV heads")
        if self.dim % 4:
            raise ValueError("model width must be divisible by four for 2D visual positions")
        if self.attention_window > self.context_window:
            raise ValueError("local attention window cannot exceed the full context window")
        if self.text_vocab < 260 or min(self.vision_codes, self.audio_codes, self.motion_codes, self.special_tokens) < 1:
            raise ValueError("each modality vocabulary must have a valid positive range")
        if (self.dim // self.attention_heads) % 2:
            raise ValueError("RoPE requires an even attention head dimension")
        if self.vocab != self.text_vocab + self.vision_codes + self.audio_codes + self.motion_codes + self.special_tokens:
            raise ValueError("unified vocabulary ranges do not sum to vocab")
        if self.pano_h % self.patch or self.pano_w % self.patch:
            raise ValueError("panorama dimensions must be divisible by patch size")
        if not 0.0 < self.ema_momentum < 1.0:
            raise ValueError("EMA momentum must be between zero and one")
        if self.audio_sample_rate != 24000 or not 1 <= self.max_video_frames <= 4:
            raise ValueError("audio must be 24 kHz and training video windows are limited to 1..4 frames")

    @property
    def vision_start(self) -> int: return self.text_vocab
    @property
    def audio_start(self) -> int: return self.vision_start + self.vision_codes
    @property
    def motion_start(self) -> int: return self.audio_start + self.audio_codes
    @property
    def special_start(self) -> int: return self.motion_start + self.motion_codes
    @property
    def head_dim(self) -> int: return self.dim // self.attention_heads

    def special_id(self, offset: int) -> int:
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset < self.special_tokens:
            raise ValueError("special-token offset is outside the reserved range")
        return self.special_start + offset

    def calculate_params(self) -> dict[str, int]:
        """Exact analytic count for the registered trainable modules in AdamModel."""
        d, h, q, kv = self.dim, self.ffn_dim, self.attention_heads, self.kv_heads
        head_dim = d // q
        # Q, K, V and output projections; SwiGLU; two RMSNorm vectors.
        block = 2 * d * d + 2 * d * (kv * head_dim) + 3 * d * h + 2 * d
        transformer_stacks = 2 * self.layers * block
        embeddings = self.vocab * d
        media = (
            (3 * self.patch * self.patch * d + d) + (d * 3 * self.patch * self.patch + 3 * self.patch * self.patch)
            + (3 * self.patch * self.patch * d + d)
            + (self.audio_bins * self.audio_group_frames * d + d)
            + (d * self.audio_bins * self.audio_group_frames + self.audio_bins * self.audio_group_frames)
        )
        jepa = 2 * (d * d + d)  # trainable online projector + predictor; EMA target is frozen
        tldm = (2 * d + 6) * 256 + 256 + (d + 256) * d + d
        predictors = 6 * ((d + 3) * 512 + 512 + 512 * d + d)
        small = 5 * d + d                 # modality embedding + final RMSNorm
        parts = {
            "embeddings": embeddings,
            "language_transformer": self.layers * block,
            "vision_transformer": self.layers * block,
            "vision_audio_motion_codecs": media,
            "jepa_projector_predictor": jepa,
            "tldm": tldm,
            "cognitive_predictors": predictors,
            "modality_and_final_norm": small,
        }
        parts["total"] = sum(parts.values())
        return parts

    def kv_cache_size_mb(self, context: Optional[int] = None, dtype_bytes: int = 2) -> float:
        tokens = min(context or self.context_window, self.attention_window)
        size = 2 * self.layers * tokens * self.kv_heads * self.head_dim * dtype_bytes
        return round(size / (1024 * 1024), 2)

    def to_dict(self) -> dict[str, Any]: return asdict(self)

    @property
    def fingerprint(self) -> str:
        raw = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Modern shared model: GQA + RoPE + RMSNorm + SwiGLU + chunked local SDPA
# ---------------------------------------------------------------------------

class RMSNorm(nn.Module):
    def __init__(self, dim: int, eps: float = 1e-6) -> None:
        super().__init__(); self.weight = nn.Parameter(torch.ones(dim)); self.eps = eps
    def forward(self, x: torch.Tensor) -> torch.Tensor:
        y = x.float() * torch.rsqrt(x.float().pow(2).mean(dim=-1, keepdim=True) + self.eps)
        return y.to(x.dtype) * self.weight


def _apply_rope(q: torch.Tensor, k: torch.Tensor, positions: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
    d = q.shape[-1]
    inv = 1.0 / (10000 ** (torch.arange(0, d, 2, device=q.device, dtype=torch.float32) / d))
    freq = positions.to(torch.float32).unsqueeze(-1) * inv
    cos, sin = freq.cos().to(q.dtype).unsqueeze(0).unsqueeze(0), freq.sin().to(q.dtype).unsqueeze(0).unsqueeze(0)
    def rotate(x: torch.Tensor) -> torch.Tensor:
        even, odd = x[..., 0::2], x[..., 1::2]
        return torch.stack((even * cos - odd * sin, even * sin + odd * cos), dim=-1).flatten(-2)
    return rotate(q), rotate(k)


class KVCache:
    """Per-session KV cache. It is never shared across users or requests."""
    def __init__(self, layers: int, window: int) -> None:
        self.layers, self.window = layers, window
        self.values: dict[int, tuple[torch.Tensor, torch.Tensor]] = {}
        self.total_tokens = 0
    def get(self, index: int) -> Optional[tuple[torch.Tensor, torch.Tensor]]: return self.values.get(index)
    def set(self, index: int, key: torch.Tensor, value: torch.Tensor) -> None: self.values[index] = (key, value)
    def advance(self, count: int) -> None: self.total_tokens += count
    def clear(self) -> None: self.values.clear(); self.total_tokens = 0


class GroupedQueryAttention(nn.Module):
    def __init__(self, cfg: AdamConfig) -> None:
        super().__init__()
        d, hd = cfg.dim, cfg.head_dim
        self.q_heads, self.kv_heads, self.head_dim = cfg.attention_heads, cfg.kv_heads, hd
        self.window = cfg.attention_window
        self.q_proj = nn.Linear(d, self.q_heads * hd, bias=False)
        self.k_proj = nn.Linear(d, self.kv_heads * hd, bias=False)
        self.v_proj = nn.Linear(d, self.kv_heads * hd, bias=False)
        self.o_proj = nn.Linear(d, d, bias=False)

    def forward(self, x: torch.Tensor, *, causal: bool, cache: Optional[KVCache] = None,
                layer_index: int = 0, attention_mask: Optional[torch.Tensor] = None) -> torch.Tensor:
        b, t, d = x.shape
        start = cache.total_tokens if cache is not None else 0
        if attention_mask is not None:
            if cache is not None:
                raise ValueError("padding masks are not supported with incremental KV-cache decoding")
            if attention_mask.shape != (b, t):
                raise ValueError("attention_mask must match [batch, sequence]")
            attention_mask = attention_mask.to(device=x.device, dtype=torch.bool)
            if not bool(attention_mask.any(dim=1).all()):
                raise ValueError("every batch row needs at least one visible token")
        q = self.q_proj(x).view(b, t, self.q_heads, self.head_dim).transpose(1, 2)
        k = self.k_proj(x).view(b, t, self.kv_heads, self.head_dim).transpose(1, 2)
        v = self.v_proj(x).view(b, t, self.kv_heads, self.head_dim).transpose(1, 2)
        q_pos = torch.arange(start, start + t, device=x.device)
        q, k = _apply_rope(q, k, q_pos)
        past = cache.get(layer_index) if cache is not None else None
        past_len = past[0].shape[2] if past is not None else 0
        key_start = start - past_len
        if past is not None:
            # Keep all keys needed by this incoming block for attention. Trim only
            # the persistent cache after computing the current block's context.
            k = torch.cat((past[0], k), dim=2)
            v = torch.cat((past[1], v), dim=2)
        if cache is not None:
            cache_k = k[:, :, -cache.window:, :] if k.shape[2] > cache.window else k
            cache_v = v[:, :, -cache.window:, :] if v.shape[2] > cache.window else v
            cache.set(layer_index, cache_k.detach(), cache_v.detach())

        key_len = k.shape[2]
        # Chunked local SDPA keeps a 32K prompt from allocating a dense T×T mask.
        # Each query block sees only its configured causal/sliding neighborhood.
        if t > 2048:
            query_chunks = []
            query_block = 256
            for query_start in range(0, t, query_block):
                query_end = min(t, query_start + query_block)
                q_chunk = q[:, :, query_start:query_end, :]
                absolute_q = q_pos[query_start:query_end]
                if causal:
                    local_start = max(0, int(absolute_q[0].item()) - key_start - self.window + 1)
                    local_end = min(key_len, int(absolute_q[-1].item()) - key_start + 1)
                else:
                    local_start = max(0, int(absolute_q[0].item()) - key_start - self.window + 1)
                    local_end = min(key_len, int(absolute_q[-1].item()) - key_start + self.window)
                local_start = max(0, local_start)
                local_end = max(local_start + 1, local_end)
                k_chunk = k[:, :, local_start:local_end, :]
                v_chunk = v[:, :, local_start:local_end, :]
                absolute_k = key_start + torch.arange(local_start, local_end, device=x.device)
                if causal:
                    allowed = ((absolute_k.unsqueeze(0) <= absolute_q.unsqueeze(1))
                               & ((absolute_q.unsqueeze(1) - absolute_k.unsqueeze(0)) < self.window))
                else:
                    allowed = (absolute_q.unsqueeze(1) - absolute_k.unsqueeze(0)).abs() < self.window
                allowed = allowed.view(1, 1, query_end - query_start, local_end - local_start).expand(b, 1, -1, -1)
                if attention_mask is not None:
                    allowed = allowed & attention_mask[:, None, None, local_start:local_end]
                chunk_output = F.scaled_dot_product_attention(
                    q_chunk, k_chunk, v_chunk, attn_mask=allowed,
                    dropout_p=0.0, is_causal=False, enable_gqa=True,
                )
                query_chunks.append(chunk_output)
            y = torch.cat(query_chunks, dim=2)
        elif cache is None and attention_mask is None and causal and self.window >= t:
            y = F.scaled_dot_product_attention(q, k, v, dropout_p=0.0, is_causal=True, enable_gqa=True)
        elif cache is None and attention_mask is None and not causal and self.window >= t:
            y = F.scaled_dot_product_attention(q, k, v, dropout_p=0.0, is_causal=False, enable_gqa=True)
        else:
            k_pos = key_start + torch.arange(key_len, device=x.device)
            if causal:
                allowed = (k_pos.unsqueeze(0) <= q_pos.unsqueeze(1)) & ((q_pos.unsqueeze(1) - k_pos.unsqueeze(0)) < self.window)
            else:
                allowed = (q_pos.unsqueeze(1) - k_pos.unsqueeze(0)).abs() < self.window
            allowed = allowed.unsqueeze(0).expand(b, -1, -1)
            if attention_mask is not None:
                allowed = allowed & attention_mask[:, None, :]
            mask = allowed.view(b, 1, t, key_len) if not bool(allowed.all()) else None
            y = F.scaled_dot_product_attention(q, k, v, attn_mask=mask, dropout_p=0.0, is_causal=False, enable_gqa=True)
        return self.o_proj(y.transpose(1, 2).contiguous().view(b, t, d))


class SwiGLU(nn.Module):
    def __init__(self, dim: int, hidden: int) -> None:
        super().__init__()
        self.gate = nn.Linear(dim, hidden, bias=False)
        self.up = nn.Linear(dim, hidden, bias=False)
        self.down = nn.Linear(hidden, dim, bias=False)
    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.down(F.silu(self.gate(x)) * self.up(x))


class TransformerBlock(nn.Module):
    def __init__(self, cfg: AdamConfig) -> None:
        super().__init__()
        self.norm1, self.norm2 = RMSNorm(cfg.dim), RMSNorm(cfg.dim)
        self.attn = GroupedQueryAttention(cfg)
        self.mlp = SwiGLU(cfg.dim, cfg.ffn_dim)
    def forward(self, x: torch.Tensor, *, causal: bool, cache: Optional[KVCache] = None,
                layer_index: int = 0, attention_mask: Optional[torch.Tensor] = None) -> torch.Tensor:
        x = x + self.attn(self.norm1(x), causal=causal, cache=cache, layer_index=layer_index,
                          attention_mask=attention_mask)
        return x + self.mlp(self.norm2(x))


def _patchify(images: torch.Tensor, patch: int) -> torch.Tensor:
    if images.ndim != 4 or images.shape[1] != 3:
        raise ValueError("images must have shape [batch,3,height,width]")
    b, c, h, w = images.shape
    if h % patch or w % patch: raise ValueError("image height and width must be divisible by patch size")
    return images.reshape(b, c, h // patch, patch, w // patch, patch).permute(0, 2, 4, 3, 5, 1).reshape(b, -1, patch * patch * c)


def _unpatchify(patches: torch.Tensor, height: int, width: int, patch: int) -> torch.Tensor:
    b, n, flat = patches.shape
    channels = flat // (patch * patch)
    expected = (height // patch) * (width // patch)
    if flat != channels * patch * patch or n != expected: raise ValueError("patch tensor shape mismatch")
    return patches.reshape(b, height // patch, width // patch, patch, patch, channels).permute(0, 5, 1, 3, 2, 4).reshape(b, channels, height, width)


def _sincos_2d(height: int, width: int, dim: int, device: torch.device, dtype: torch.dtype) -> torch.Tensor:
    """Parameter-free 2D positions; panorama columns remain spatially ordered."""
    if dim % 4:
        raise ValueError("2D sinusoidal position encoding requires width divisible by four")
    quarter = dim // 4
    inv = 1.0 / (10000 ** (torch.arange(quarter, device=device, dtype=torch.float32) / max(1, quarter)))
    y = torch.arange(height, device=device, dtype=torch.float32)[:, None] * inv[None, :]
    x = torch.arange(width, device=device, dtype=torch.float32)[:, None] * inv[None, :]
    y_part = torch.cat((y.sin(), y.cos()), dim=-1)[:, None, :].expand(height, width, -1)
    x_part = torch.cat((x.sin(), x.cos()), dim=-1)[None, :, :].expand(height, width, -1)
    return torch.cat((y_part, x_part), dim=-1).reshape(1, height * width, dim).to(dtype)


def sigreg_loss(z: torch.Tensor, slices: int = 32, knots: int = 17) -> torch.Tensor:
    """Characteristic-function isotropy regularizer with a variance floor."""
    z = z.reshape(-1, z.shape[-1]).float()
    if z.shape[0] < 2: return z.new_zeros(())
    z = (z - z.mean(0, keepdim=True)) / (z.std(0, unbiased=False, keepdim=True) + 1e-6)
    directions = torch.randn(z.shape[1], slices, device=z.device)
    directions = F.normalize(directions, dim=0)
    projections = z @ directions
    grid = torch.linspace(-3, 3, knots, device=z.device)
    phase = projections.unsqueeze(-1) * grid.view(1, 1, -1)
    real, imag = phase.cos().mean(0), phase.sin().mean(0)
    target = torch.exp(-0.5 * grid.square()).view(1, -1)
    isotropy = (((real - target).square() + imag.square()) * target).mean()
    floor = F.relu(1.0 - z.std(0, unbiased=False)).mean()
    return isotropy + 0.1 * floor


class AdamModel(nn.Module):
    """One canonical multimodal model. Image/audio/video feed the same token space and LM head."""
    def __init__(self, cfg: Optional[AdamConfig] = None) -> None:
        super().__init__(); self.cfg = cfg or AdamConfig()
        c, d = self.cfg, self.cfg.dim
        self.token_embedding = nn.Embedding(c.vocab, d)
        self.modality_embedding = nn.Embedding(5, d)
        self.language_layers = nn.ModuleList([TransformerBlock(c) for _ in range(c.layers)])
        self.vision_layers = nn.ModuleList([TransformerBlock(c) for _ in range(c.layers)])
        self.final_norm = RMSNorm(d)
        self.lm_head = nn.Linear(d, c.vocab, bias=False)
        self.lm_head.weight = self.token_embedding.weight
        patch_dim = 3 * c.patch * c.patch
        self.vision_patch_embed = nn.Linear(patch_dim, d)
        self.vision_patch_decode = nn.Linear(d, patch_dim)
        self.motion_encoder = nn.Linear(patch_dim, d)
        audio_dim = c.audio_bins * c.audio_group_frames
        self.audio_encoder = nn.Linear(audio_dim, d)
        self.audio_decoder = nn.Linear(d, audio_dim)
        self.jepa_projector = nn.Linear(d, d)
        self.jepa_predictor = nn.Linear(d, d)
        self.predictor_heads = nn.ModuleList([
            nn.Sequential(nn.Linear(d + 3, 512), nn.GELU(), nn.Linear(512, d)) for _ in range(6)
        ])
        self.tldm_condition = nn.Linear(2 * d + 6, 256)
        self.tldm_denoiser = nn.Linear(d + 256, d)
        beta = torch.linspace(1e-4, 0.02, c.diffusion_steps)
        self.register_buffer("tldm_alpha_bar", torch.cumprod(1.0 - beta, dim=0))
        self._init_weights()
        # Full momentum target encoder: frozen, checkpointed, and excluded from
        # the 307M trainable-parameter contract and optimizer state.
        self.ema_vision_patch_embed = copy.deepcopy(self.vision_patch_embed)
        self.ema_vision_layers = copy.deepcopy(self.vision_layers)
        self.ema_jepa_projector = copy.deepcopy(self.jepa_projector)
        for target in (self.ema_vision_patch_embed, self.ema_vision_layers, self.ema_jepa_projector):
            target.requires_grad_(False)
            target.eval()

    def train(self, mode: bool = True):
        super().train(mode)
        # Momentum teacher branches are inference-only even while the student trains.
        self.ema_vision_patch_embed.eval()
        self.ema_vision_layers.eval()
        self.ema_jepa_projector.eval()
        return self

    def _init_weights(self) -> None:
        nn.init.normal_(self.token_embedding.weight, mean=0.0, std=0.02)
        nn.init.normal_(self.modality_embedding.weight, mean=0.0, std=0.01)
        nn.init.normal_(self.vision_patch_embed.weight, std=0.02)
        nn.init.normal_(self.audio_encoder.weight, std=0.02)
        nn.init.normal_(self.motion_encoder.weight, std=0.02)
        self.lm_head.weight = self.token_embedding.weight

    def actual_parameter_count(self) -> int:
        return sum(p.numel() for p in self.parameters() if p.requires_grad)

    def parameter_report(self) -> dict[str, Any]:
        analytic = self.cfg.calculate_params()
        return {
            "name": "Adam", "trainable_parameters": self.actual_parameter_count(),
            "analytic_parameters": analytic["total"], "parameter_match": self.actual_parameter_count() == analytic["total"],
            "parameters_millions": round(self.actual_parameter_count() / 1e6, 3),
            "fp16_weight_gib": round(self.actual_parameter_count() * 2 / (1024 ** 3), 3),
            "fp32_weight_gib": round(self.actual_parameter_count() * 4 / (1024 ** 3), 3),
            "kv_cache_mib_per_sequence": self.cfg.kv_cache_size_mb(),
            "ema_teacher_parameters_frozen": sum(p.numel() for m in (self.ema_vision_patch_embed, self.ema_vision_layers, self.ema_jepa_projector) for p in m.parameters()),
            "config_sha256": self.cfg.fingerprint, "breakdown": analytic,
        }

    def _modality_ids(self, ids: torch.Tensor) -> torch.Tensor:
        c = self.cfg
        out = torch.zeros_like(ids)
        out = torch.where((ids >= c.vision_start) & (ids < c.audio_start), 1, out)
        out = torch.where((ids >= c.audio_start) & (ids < c.motion_start), 2, out)
        out = torch.where((ids >= c.motion_start) & (ids < c.special_start), 3, out)
        out = torch.where(ids >= c.special_start, 4, out)
        return out.long()

    def _run_stack(self, x: torch.Tensor, blocks: nn.ModuleList, *, causal: bool,
                   cache: Optional[KVCache] = None, offset: int = 0,
                   attention_mask: Optional[torch.Tensor] = None) -> torch.Tensor:
        for i, block in enumerate(blocks):
            idx = offset + i
            if self.training and self.cfg.gradient_checkpointing and cache is None and x.requires_grad:
                x = checkpoint(lambda z, layer=block: layer(z, causal=causal, attention_mask=attention_mask),
                                x, use_reentrant=False)
            else:
                x = block(x, causal=causal, cache=cache, layer_index=idx, attention_mask=attention_mask)
        return x

    def forward_hidden(self, ids: torch.Tensor, *, causal: bool = True,
                       cache: Optional[KVCache] = None,
                       attention_mask: Optional[torch.Tensor] = None) -> torch.Tensor:
        if ids.ndim != 2 or ids.shape[1] < 1: raise ValueError("token IDs must be [batch, non-empty sequence]")
        if ids.shape[1] > self.cfg.context_window: raise ValueError("input exceeds the configured 32K context")
        if ids.min().item() < 0 or ids.max().item() >= self.cfg.vocab: raise ValueError("token ID outside unified vocabulary")
        start = cache.total_tokens if cache is not None else 0
        if cache is not None and start + ids.shape[1] > self.cfg.context_window:
            raise ValueError("generation reached the configured context limit")
        # RoPE inside each attention block supplies positions; no learned absolute table is needed.
        if attention_mask is not None:
            if attention_mask.shape != ids.shape:
                raise ValueError("attention_mask must have the same shape as token IDs")
            attention_mask = attention_mask.to(device=ids.device, dtype=torch.bool)
        x = self.token_embedding(ids) + self.modality_embedding(self._modality_ids(ids))
        x = self._run_stack(x, self.language_layers, causal=causal, cache=cache, attention_mask=attention_mask)
        x = self.final_norm(x)
        if cache is not None: cache.advance(ids.shape[1])
        return x

    def forward(self, ids: torch.Tensor, *, causal: bool = True,
                cache: Optional[KVCache] = None,
                attention_mask: Optional[torch.Tensor] = None) -> torch.Tensor:
        return self.lm_head(self.forward_hidden(ids, causal=causal, cache=cache, attention_mask=attention_mask))

    def encode_image(self, images: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        patches = _patchify(images.float(), self.cfg.patch)
        features = self.vision_patch_embed(patches)
        gh, gw = images.shape[-2] // self.cfg.patch, images.shape[-1] // self.cfg.patch
        features = features + _sincos_2d(gh, gw, self.cfg.dim, features.device, features.dtype)
        features = self._run_stack(features, self.vision_layers, causal=False)
        codebook = self.token_embedding.weight[self.cfg.vision_start:self.cfg.audio_start]
        flat, cb = features.reshape(-1, self.cfg.dim).float(), codebook.float()
        dist = flat.square().sum(1, keepdim=True) - 2 * flat @ cb.t() + cb.square().sum(1).unsqueeze(0)
        ids = dist.argmin(-1).view(features.shape[:2]) + self.cfg.vision_start
        quantized = F.embedding(ids, self.token_embedding.weight)
        commitment = F.mse_loss(features.float(), quantized.detach().float()) + 0.25 * F.mse_loss(quantized.float(), features.detach().float())
        straight = features + (quantized - features).detach()
        return ids, straight, commitment

    def decode_image(self, latents: torch.Tensor, height: int, width: int) -> torch.Tensor:
        patches = torch.sigmoid(self.vision_patch_decode(latents))
        return _unpatchify(patches, height, width, self.cfg.patch)

    def encode_audio(self, log_mel: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, tuple[int, int]]:
        if log_mel.ndim != 3 or log_mel.shape[-1] != self.cfg.audio_bins:
            raise ValueError("log_mel must be [batch, frames, audio_bins]")
        original = (log_mel.shape[1], log_mel.shape[2])
        g = self.cfg.audio_group_frames
        pad = (-log_mel.shape[1]) % g
        if pad: log_mel = F.pad(log_mel, (0, 0, 0, pad))
        grouped = log_mel.reshape(log_mel.shape[0], -1, self.cfg.audio_bins * g)
        features = self.audio_encoder(grouped)
        cb = self.token_embedding.weight[self.cfg.audio_start:self.cfg.motion_start]
        flat = features.reshape(-1, self.cfg.dim).float(); code = cb.float()
        dist = flat.square().sum(1, keepdim=True) - 2 * flat @ code.t() + code.square().sum(1).unsqueeze(0)
        ids = dist.argmin(-1).view(features.shape[:2]) + self.cfg.audio_start
        quantized = F.embedding(ids, self.token_embedding.weight)
        loss = F.mse_loss(features.float(), quantized.detach().float()) + 0.25 * F.mse_loss(quantized.float(), features.detach().float())
        return ids, features + (quantized - features).detach(), loss, original

    def decode_audio(self, latents: torch.Tensor, original_frames: int) -> torch.Tensor:
        out = self.audio_decoder(latents).reshape(latents.shape[0], -1, self.cfg.audio_bins)
        return out[:, :original_frames, :]

    def encode_motion(self, frame_delta: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        patches = _patchify(frame_delta.float(), self.cfg.patch)
        features = self.motion_encoder(patches)
        cb = self.token_embedding.weight[self.cfg.motion_start:self.cfg.special_start]
        flat, code = features.reshape(-1, self.cfg.dim).float(), cb.float()
        dist = flat.square().sum(1, keepdim=True) - 2 * flat @ code.t() + code.square().sum(1).unsqueeze(0)
        ids = dist.argmin(-1).view(features.shape[:2]) + self.cfg.motion_start
        quantized = F.embedding(ids, self.token_embedding.weight)
        loss = F.mse_loss(features.float(), quantized.detach().float()) + 0.25 * F.mse_loss(quantized.float(), features.detach().float())
        return ids, features + (quantized - features).detach(), loss

    def jepa_360_loss(self, panoramas: torch.Tensor, shift_patches: int = 1) -> tuple[torch.Tensor, dict[str, float]]:
        if panoramas.ndim != 4: raise ValueError("panoramas must be BCHW")
        shift = shift_patches * self.cfg.patch
        student_view = torch.roll(panoramas, shifts=shift, dims=-1)
        student = self.vision_patch_embed(_patchify(student_view.float(), self.cfg.patch))
        teacher = self.ema_vision_patch_embed(_patchify(panoramas.float(), self.cfg.patch))
        gh, gw = panoramas.shape[-2] // self.cfg.patch, panoramas.shape[-1] // self.cfg.patch
        position = _sincos_2d(gh, gw, self.cfg.dim, student.device, student.dtype)
        student, teacher = student + position, teacher + position
        student = self._run_stack(student, self.vision_layers, causal=False)
        with torch.no_grad():
            teacher = self._run_stack(teacher, self.ema_vision_layers, causal=False)
            width = panoramas.shape[-1] // self.cfg.patch
            teacher = torch.roll(teacher.reshape(teacher.shape[0], panoramas.shape[-2] // self.cfg.patch, width, -1), shifts=shift_patches, dims=2).reshape_as(teacher)
            target = self.ema_jepa_projector(teacher)
        pred = self.jepa_predictor(self.jepa_projector(student))
        cos = F.cosine_similarity(pred, target, dim=-1)
        std = pred.float().std(dim=(0, 1), unbiased=False).mean()
        loss = (1 - cos).mean() + 0.05 * F.relu(0.1 - std) + 0.01 * sigreg_loss(pred)
        return loss, {"jepa_cosine": float(cos.detach().mean()), "jepa_std": float(std.detach())}

    @torch.no_grad()
    def update_ema_teacher(self) -> None:
        m = self.cfg.ema_momentum
        online_groups = (self.vision_patch_embed, self.vision_layers, self.jepa_projector)
        target_groups = (self.ema_vision_patch_embed, self.ema_vision_layers, self.ema_jepa_projector)
        for online, target in zip(online_groups, target_groups):
            for source_parameter, target_parameter in zip(online.parameters(), target.parameters()):
                target_parameter.mul_(m).add_(source_parameter, alpha=1.0 - m)

    def waveform_to_log_mel(self, waveform: torch.Tensor, sample_rate: int = 24000) -> torch.Tensor:
        """Convert mono/stereo waveform to log-mel features without pretrained weights."""
        if sample_rate != self.cfg.audio_sample_rate:
            raise ValueError(f"audio must be resampled to {self.cfg.audio_sample_rate} Hz")
        if waveform.ndim == 3: waveform = waveform.mean(dim=1)
        if waveform.ndim != 2: raise ValueError("waveform must be [batch,samples] or [batch,channels,samples]")
        waveform = waveform.float()
        n_fft, hop = 400, 160
        spec = torch.stft(waveform, n_fft=n_fft, hop_length=hop, win_length=n_fft,
                          window=torch.hann_window(n_fft, device=waveform.device), center=True,
                          pad_mode="constant", return_complex=True).abs().square()
        hz = torch.linspace(0, sample_rate / 2, spec.shape[1], device=waveform.device)
        mel_max = 2595.0 * math.log10(1.0 + (sample_rate / 2) / 700.0)
        mel = torch.linspace(0.0, mel_max, self.cfg.audio_bins + 2, device=waveform.device)
        points = 700.0 * (torch.pow(10.0, mel / 2595.0) - 1.0)
        filters = []
        for i in range(self.cfg.audio_bins):
            left, center, right = points[i:i+3]
            up = (hz-left) / (center-left).clamp_min(1e-6)
            down = (right-hz) / (right-center).clamp_min(1e-6)
            filters.append(torch.minimum(up, down).clamp(0, 1))
        bank = torch.stack(filters)
        return torch.log(torch.einsum("mf,bft->btm", bank, spec).clamp_min(1e-6))

    def encode_video(self, frames: torch.Tensor) -> dict[str, Any]:
        """Encode a deterministic contiguous window of up to four RGB frames."""
        if frames.ndim != 5 or not 1 <= frames.shape[1] <= self.cfg.max_video_frames:
            raise ValueError(f"video training requires 1..{self.cfg.max_video_frames} frames")
        per_frame, motion, total = [], [], frames.new_zeros(())
        for index in range(frames.shape[1]):
            ids, latents, qloss = self.encode_image(frames[:, index])
            per_frame.append({"ids": ids, "latents": latents})
            total = total + qloss
            if index:
                delta = frames[:, index].float() - frames[:, index-1].float()
                motion_ids, motion_latents, motion_loss = self.encode_motion(delta)
                motion.append({"ids": motion_ids, "latents": motion_latents})
                total = total + motion_loss
        return {"frames": per_frame, "motion": motion, "codec_loss": total / max(1, frames.shape[1] + len(motion))}

    def forward_hidden_adaptive(self, ids: torch.Tensor, min_cycles: int = 1, max_cycles: int = 3,
                                tolerance: float = 0.015) -> tuple[torch.Tensor, int]:
        """Parameter-free adaptive recurrent reasoning; no KV cache is used on this path."""
        if not 1 <= min_cycles <= max_cycles <= 3:
            raise ValueError("adaptive reasoning permits 1..3 recurrent cycles")
        if ids.ndim != 2 or ids.shape[1] > self.cfg.context_window:
            raise ValueError("invalid token tensor for adaptive inference")
        x = self.token_embedding(ids) + self.modality_embedding(self._modality_ids(ids))
        previous, used = None, max_cycles
        for cycle in range(max_cycles):
            x = self._run_stack(x, self.language_layers, causal=True)
            logits = self.lm_head(self.final_norm(x)[:, -1, :]).float()
            if cycle + 1 >= min_cycles and previous is not None:
                delta = (torch.softmax(logits, -1) - torch.softmax(previous, -1)).abs().mean()
                if float(delta.detach()) <= tolerance:
                    used = cycle + 1
                    break
            previous = logits
        return self.final_norm(x), used

    def predict_cognitive_domains(self, pooled_state: torch.Tensor,
                                   context_features: Optional[torch.Tensor] = None) -> dict[str, torch.Tensor]:
        """Project one shared latent into six advisory domains; these heads are learned parameters."""
        if pooled_state.ndim == 1:
            pooled_state = pooled_state.unsqueeze(0)
        if pooled_state.ndim != 2 or pooled_state.shape[-1] != self.cfg.dim:
            raise ValueError("pooled_state must have shape [batch, model_width]")
        if context_features is None:
            context_features = pooled_state.new_zeros((pooled_state.shape[0], 3))
        if context_features.ndim == 1:
            context_features = context_features.unsqueeze(0)
        if context_features.shape != (pooled_state.shape[0], 3):
            raise ValueError("context_features must have shape [batch, 3]")
        values = torch.cat((pooled_state, context_features.to(pooled_state)), dim=-1)
        names = ("physical", "social", "ethical", "logical", "emotional", "technical")
        return {name: head(values) for name, head in zip(names, self.predictor_heads)}

    def jepa_memory_loss(self, current_tokens: torch.Tensor, next_tokens: torch.Tensor) -> torch.Tensor:
        """JEPA next-chunk prediction for the 32K memory pyramid."""
        with torch.no_grad():
            target_hidden = self.forward_hidden(next_tokens).mean(1)
            target = self.ema_jepa_projector(target_hidden)
        current = self.forward_hidden(current_tokens).mean(1)
        prediction = self.jepa_predictor(self.jepa_projector(current))
        cosine = 1.0 - F.cosine_similarity(prediction, target, dim=-1).mean()
        return cosine + 0.01 * sigreg_loss(prediction)

    def tldm_loss(self, clean: torch.Tensor, goal: torch.Tensor, memory: torch.Tensor,
                  heart: torch.Tensor) -> torch.Tensor:
        if clean.ndim != 3: raise ValueError("clean trajectory must be [batch,steps,dim]")
        b = clean.shape[0]
        t = torch.randint(0, self.cfg.diffusion_steps, (b,), device=clean.device)
        ab = self.tldm_alpha_bar[t].view(b, 1, 1)
        noise = torch.randn_like(clean)
        noisy = torch.sqrt(ab) * clean + torch.sqrt(1 - ab) * noise
        cond = torch.tanh(self.tldm_condition(torch.cat((goal, memory, heart), -1)))
        cond = cond.unsqueeze(1).expand(-1, clean.shape[1], -1)
        # Fixed Fourier time features are parameter-free and occupy the condition channel.
        time_feature = (t.float() / max(1, self.cfg.diffusion_steps - 1)).view(b, 1, 1)
        cond = cond + time_feature
        pred = self.tldm_denoiser(torch.cat((noisy, cond), -1))
        return F.mse_loss(pred, noise)

    def tldm_sample(self, goal: torch.Tensor, memory: torch.Tensor, heart: torch.Tensor,
                    steps: Optional[int] = None) -> torch.Tensor:
        steps = min(steps or self.cfg.diffusion_steps, self.cfg.diffusion_steps)
        b = goal.shape[0]
        x = torch.randn(b, self.cfg.traj_len, self.cfg.dim, device=goal.device)
        cond = torch.tanh(self.tldm_condition(torch.cat((goal, memory, heart), -1))).unsqueeze(1)
        for t in reversed(range(steps)):
            beta = 1.0 - (self.tldm_alpha_bar[t] / self.tldm_alpha_bar[t - 1].clamp_min(1e-8) if t else self.tldm_alpha_bar[t])
            time_feature = x.new_full((b, self.cfg.traj_len, 1), t / max(1, self.cfg.diffusion_steps - 1))
            pred = self.tldm_denoiser(torch.cat((x, cond.expand(-1, self.cfg.traj_len, -1) + time_feature), -1))
            x = (x - beta / torch.sqrt(1 - self.tldm_alpha_bar[t] + 1e-8) * pred) / torch.sqrt(1 - beta + 1e-8)
            if t: x = x + torch.sqrt(beta) * torch.randn_like(x)
        return F.normalize(x, dim=-1)

    def tldm_masked_loss(self, ids: torch.Tensor, mask_probability: float = 0.15,
                         attention_mask: Optional[torch.Tensor] = None) -> torch.Tensor:
        if not 0.0 < mask_probability < 1.0: raise ValueError("mask_probability must be in (0,1)")
        mask_id = self.cfg.special_id(3)
        valid = torch.ones_like(ids, dtype=torch.bool) if attention_mask is None else attention_mask.bool()
        select = (torch.rand_like(ids.float()) < mask_probability) & valid
        if not bool(select.any()):
            valid_positions = valid.nonzero(as_tuple=False)
            if not len(valid_positions): raise ValueError("T-LDM batch contains no valid tokens")
            select[tuple(valid_positions[-1].tolist())] = True
        corrupted = ids.clone(); corrupted[select] = mask_id
        visible = self.forward_hidden(corrupted, causal=False, attention_mask=valid)
        latent_slots = min(self.cfg.latent_slots, visible.shape[1])
        valid_float = valid.to(dtype=visible.dtype).unsqueeze(1)
        numerator = F.adaptive_avg_pool1d((visible * valid.unsqueeze(-1)).transpose(1, 2), latent_slots)
        denominator = F.adaptive_avg_pool1d(valid_float, latent_slots).clamp_min(1e-6)
        latent = (numerator / denominator).transpose(1, 2)
        latent_mask = denominator.squeeze(1) > 0
        thought = self._run_stack(latent, self.language_layers, causal=False, attention_mask=latent_mask)
        context = F.interpolate(thought.transpose(1, 2), size=visible.shape[1], mode="linear", align_corners=False).transpose(1, 2)
        writer = self._run_stack(visible + context, self.language_layers, causal=False, attention_mask=valid)
        logits = self.lm_head(self.final_norm(writer))
        return F.cross_entropy(logits[select], ids[select])

    @torch.no_grad()
    def generate_tokens(self, prompt: torch.Tensor, max_new_tokens: int,
                        allowed_range: tuple[int, int], *, stop_token_ids: Sequence[int] = (),
                        temperature: float = 0.7, top_k: int = 40) -> torch.Tensor:
        """Autoregressive decode inside an explicitly bounded unified-vocabulary range."""
        if prompt.ndim != 2 or prompt.shape[1] == 0:
            raise ValueError("prompt must be a non-empty [batch,sequence] tensor")
        prompt = prompt.to(device=self.token_embedding.weight.device, dtype=torch.long)
        if not 0 < temperature <= 5 or max_new_tokens < 0:
            raise ValueError("invalid generation settings")
        lo, hi = allowed_range
        if not 0 <= lo < hi <= self.cfg.vocab:
            raise ValueError("invalid allowed token range")
        if prompt.shape[1] + max_new_tokens > self.cfg.context_window:
            raise ValueError("prompt plus generated tokens exceed Adam's 32K context")
        stops = {int(i) for i in stop_token_ids}
        if any(i < 0 or i >= self.cfg.vocab for i in stops):
            raise ValueError("stop token is outside the unified vocabulary")
        allowed = torch.zeros(self.cfg.vocab, dtype=torch.bool, device=prompt.device)
        allowed[lo:hi] = True
        for token in stops:
            allowed[token] = True
        self.eval()
        cache = KVCache(len(self.language_layers), self.cfg.attention_window)
        logits = self.forward(prompt, cache=cache)[:, -1, :].float()
        output = prompt
        for _ in range(max_new_tokens):
            scores = (logits / temperature).masked_fill(~allowed, float("-inf"))
            if top_k and top_k < int(allowed.sum()):
                threshold = torch.topk(scores, top_k, dim=-1).values[:, -1:]
                scores = scores.masked_fill(scores < threshold, float("-inf"))
            nxt = torch.multinomial(torch.softmax(scores, -1), 1)
            output = torch.cat((output, nxt), dim=1)
            if stops and bool(torch.isin(nxt, torch.tensor(sorted(stops), device=nxt.device)).all()):
                break
            logits = self.forward(nxt, cache=cache)[:, -1, :].float()
        return output

    @torch.no_grad()
    def generate(self, prompt: torch.Tensor, max_new_tokens: int = 128,
                 temperature: float = 0.7, top_k: int = 40) -> torch.Tensor:
        """Generate text tokens only; the shared vocabulary is range-masked."""
        return self.generate_tokens(
            prompt, max_new_tokens, (0, self.cfg.text_vocab),
            stop_token_ids=(self.cfg.special_id(SPECIAL_TOKENS["EOS"]),),
            temperature=temperature, top_k=top_k,
        )

    @torch.no_grad()
    def generate_tool_payload(self, prompt: torch.Tensor, max_new_tokens: int = 96,
                              temperature: float = 0.4, top_k: int = 24) -> torch.Tensor:
        return self.generate_tokens(
            prompt, max_new_tokens, (0, self.cfg.text_vocab),
            stop_token_ids=(self.cfg.special_id(SPECIAL_TOKENS["TOOL_END"]),
                            self.cfg.special_id(SPECIAL_TOKENS["EOS"])),
            temperature=temperature, top_k=top_k,
        )

    @torch.no_grad()
    def generate_image(self, prompt: Optional[torch.Tensor] = None, *,
                       temperature: float = 0.8, top_k: int = 40) -> tuple[torch.Tensor, torch.Tensor]:
        device = self.token_embedding.weight.device
        if prompt is None:
            prompt = torch.tensor([[self.cfg.special_id(SPECIAL_TOKENS["BOS"]),
                                    self.cfg.special_id(SPECIAL_TOKENS["IMAGE_START"])]],
                                  device=device, dtype=torch.long)
        else:
            marker = torch.full((prompt.shape[0], 1), self.cfg.special_id(SPECIAL_TOKENS["IMAGE_START"]),
                                device=prompt.device, dtype=torch.long)
            prompt = torch.cat((prompt, marker), dim=1)
        count = (self.cfg.pano_h // self.cfg.patch) * (self.cfg.pano_w // self.cfg.patch)
        generated = self.generate_tokens(
            prompt, count, (self.cfg.vision_start, self.cfg.audio_start),
            temperature=temperature, top_k=top_k,
        )
        codes = generated[:, prompt.shape[1]:]
        if codes.shape[1] != count:
            raise RuntimeError("image decoder did not receive the complete patch-code sequence")
        latents = F.embedding(codes, self.token_embedding.weight)
        image = self.decode_image(latents, self.cfg.pano_h, self.cfg.pano_w)
        return codes, image

    @torch.no_grad()
    def generate_audio(self, code_count: int, prompt: Optional[torch.Tensor] = None, *,
                       temperature: float = 0.8, top_k: int = 40) -> tuple[torch.Tensor, torch.Tensor]:
        if code_count < 1:
            raise ValueError("audio code_count must be positive")
        device = self.token_embedding.weight.device
        if prompt is None:
            prompt = torch.tensor([[self.cfg.special_id(SPECIAL_TOKENS["BOS"]),
                                    self.cfg.special_id(SPECIAL_TOKENS["AUDIO_START"])]],
                                  device=device, dtype=torch.long)
        else:
            marker = torch.full((prompt.shape[0], 1), self.cfg.special_id(SPECIAL_TOKENS["AUDIO_START"]),
                                device=prompt.device, dtype=torch.long)
            prompt = torch.cat((prompt, marker), dim=1)
        generated = self.generate_tokens(
            prompt, code_count, (self.cfg.audio_start, self.cfg.motion_start),
            temperature=temperature, top_k=top_k,
        )
        codes = generated[:, prompt.shape[1]:]
        if codes.shape[1] != code_count:
            raise RuntimeError("audio decoder did not receive the requested code count")
        latents = F.embedding(codes, self.token_embedding.weight)
        log_mel = self.audio_decoder(latents).reshape(codes.shape[0], code_count * self.cfg.audio_group_frames, self.cfg.audio_bins)
        # A neural vocoder is deliberately not claimed; log-mel is the current output contract.
        return codes, log_mel

    @torch.no_grad()
    def iter_generate_video(self, frame_count: int, *, temperature: float = 0.8,
                            top_k: int = 40, prompt: Optional[torch.Tensor] = None):
        """Yield generated panorama frames, conditioning later frames on motion/code history."""
        if isinstance(frame_count, bool) or not isinstance(frame_count, int) or not 1 <= frame_count <= 1200:
            raise ValueError("frame_count must be an integer from 1 to 1200")
        device = self.token_embedding.weight.device
        if prompt is None:
            stream = torch.tensor([[self.cfg.special_id(SPECIAL_TOKENS["BOS"]),
                                    self.cfg.special_id(SPECIAL_TOKENS["VIDEO_START"])]],
                                  device=device, dtype=torch.long)
        else:
            marker = torch.full((prompt.shape[0], 1), self.cfg.special_id(SPECIAL_TOKENS["VIDEO_START"]),
                                device=prompt.device, dtype=torch.long)
            stream = torch.cat((prompt, marker), dim=1)
        patches = (self.cfg.pano_h // self.cfg.patch) * (self.cfg.pano_w // self.cfg.patch)
        for frame_index in range(frame_count):
            if frame_index > 0:
                max_motion_prompt = self.cfg.context_window - patches - 1
                if stream.shape[1] > max_motion_prompt:
                    stream = stream[:, -max_motion_prompt:]
                motion_prefix = torch.cat((stream, stream.new_full((stream.shape[0], 1),
                                         self.cfg.special_id(SPECIAL_TOKENS["MOTION_START"]))), dim=1)
                motion_full = self.generate_tokens(
                    motion_prefix, patches, (self.cfg.motion_start, self.cfg.special_start),
                    temperature=temperature, top_k=top_k,
                )
                motion_codes = motion_full[:, motion_prefix.shape[1]:]
                if motion_codes.shape[1] != patches:
                    raise RuntimeError("video motion decoder received an incomplete code sequence")
                motion_latents = F.embedding(motion_codes, self.token_embedding.weight)
                motion_pixels = torch.tanh(_unpatchify(self.vision_patch_decode(motion_latents),
                                                       self.cfg.pano_h, self.cfg.pano_w, self.cfg.patch))
                stream = torch.cat((motion_full, motion_full.new_full((motion_full.shape[0], 1),
                                      self.cfg.special_id(SPECIAL_TOKENS["MOTION_END"]))), dim=1)
            max_prompt = self.cfg.context_window - patches - 1
            if stream.shape[1] > max_prompt:
                stream = stream[:, -max_prompt:]
            frame_prefix = torch.cat((stream, stream.new_full((stream.shape[0], 1),
                                      self.cfg.special_id(SPECIAL_TOKENS["VIDEO_FRAME"]))), dim=1)
            frame_full = self.generate_tokens(
                frame_prefix, patches, (self.cfg.vision_start, self.cfg.audio_start),
                temperature=temperature, top_k=top_k,
            )
            frame_codes = frame_full[:, frame_prefix.shape[1]:]
            if frame_codes.shape[1] != patches:
                raise RuntimeError("video frame decoder received an incomplete patch-code sequence")
            latents = F.embedding(frame_codes, self.token_embedding.weight)
            frame = self.decode_image(latents, self.cfg.pano_h, self.cfg.pano_w)
            stream = torch.cat((frame_full, frame_full.new_full((frame_full.shape[0], 1),
                                  self.cfg.special_id(SPECIAL_TOKENS["IMAGE_END"]))), dim=1)
            stream = stream[:, -self.cfg.context_window:]
            yield {"frame_index": frame_index, "frame": frame, "motion": motion_pixels if frame_index > 0 else None}


# ---------------------------------------------------------------------------
# Seven memory systems + exact raw context and a disk-backed pyramid archive
# ---------------------------------------------------------------------------

class MemoryDB:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path); Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("CREATE TABLE IF NOT EXISTS records(kind TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(kind,id))")
        self.conn.commit()
    def put(self, kind: str, key: str, value: Mapping[str, Any]) -> None:
        raw = json.dumps(dict(value), ensure_ascii=False, allow_nan=False)
        with self.lock, self.conn:
            self.conn.execute("INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(kind,id) DO UPDATE SET payload=excluded.payload, updated=excluded.updated", (kind, key, raw, time.time()))
    def list(self, kind: str) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute("SELECT payload FROM records WHERE kind=? ORDER BY updated", (kind,)).fetchall()
        return [json.loads(row[0]) for row in rows]
    def close(self) -> None:
        with self.lock: self.conn.close()


class SensoryMemory:
    def __init__(self, capacity: int = 64) -> None: self.capacity, self.items = capacity, []
    def add(self, modality: str, payload: Any) -> int:
        self.items.append({"modality": modality, "payload": payload, "time": time.time()})
        self.items = self.items[-self.capacity:]; return len(self.items)
    def latest(self) -> Optional[dict[str, Any]]: return self.items[-1] if self.items else None


class WorkingMemory:
    def __init__(self, capacity_tokens: int = 32768) -> None:
        self.capacity_tokens, self.items, self.raw_tokens = capacity_tokens, [], 0
    def add(self, text: str, tokens: int) -> dict[str, Any]:
        count = int(tokens)
        if count < 0: raise ValueError("token count cannot be negative")
        if count > self.capacity_tokens: text, count = text[-self.capacity_tokens:], self.capacity_tokens
        self.items.append((text, count)); self.raw_tokens += count
        while self.raw_tokens > self.capacity_tokens and self.items:
            _, removed = self.items.pop(0); self.raw_tokens -= removed
        return {"working_tokens": self.raw_tokens, "capacity": self.capacity_tokens, "is_raw": True, "is_compressed": False}
    def get_raw(self) -> str: return " ".join(text for text, _ in self.items)
    def clear(self) -> None: self.items.clear(); self.raw_tokens = 0


class EpisodicMemory:
    def __init__(self, db: MemoryDB, dim: int) -> None:
        self.db, self.dim = db, dim; self.events = [e for e in db.list("episodic") if not e.get("archived", False)]
    def store(self, text: str, embedding: torch.Tensor, importance: float = 0.5,
              emotion: Optional[dict[str, Any]] = None, outcome: Optional[str] = None,
              goal_id: Optional[str] = None) -> dict[str, Any]:
        if embedding.numel() != self.dim: raise ValueError("episodic embedding has wrong dimension")
        e = {"id": uuid.uuid4().hex, "time": time.time(), "text": text,
             "embedding": F.normalize(embedding.detach().float().cpu(), dim=0).tolist(),
             "importance": float(min(1.0, max(0.0, importance))), "emotion": emotion or {},
             "outcome": outcome, "goal_id": goal_id}
        self.events.append(e); self.db.put("episodic", e["id"], e); return e
    def recall(self, query: torch.Tensor, top_k: int = 5, min_importance: float = 0.0) -> list[dict[str, Any]]:
        if query.numel() != self.dim: raise ValueError("query embedding has wrong dimension")
        now = time.time(); q = F.normalize(query.detach().float().cpu(), dim=0); scored = []
        for event in self.events:
            if event["importance"] < min_importance: continue
            if event.get("embedding_semantically_compatible", True) is False: continue
            emb = torch.tensor(event["embedding"], dtype=torch.float32)
            sim = float(torch.dot(q, emb)); age_days = max(0.0, (now - event["time"]) / 86400)
            importance = float(min(1.0, max(0.0, event["importance"])))
            tau_days = 365.0 * (1.0 + 9.0 * importance)
            retention = math.exp(-age_days / tau_days)
            recency = 1.0 / (1.0 + age_days / 365.0)
            score = (0.60 * sim + 0.25 * importance + 0.15 * recency) * retention
            scored.append((score, event))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [dict(score=s, **e) for s, e in scored[:max(0, top_k)]]
    def consolidate(self) -> int:
        best: dict[str, dict[str, Any]] = {}
        for event in self.events:
            key = hashlib.sha256(event["text"].strip().casefold().encode()).hexdigest()
            current = best.get(key)
            if current is None or event["importance"] > current["importance"]:
                if current is not None:
                    current["archived"] = True; current["consolidated_into"] = event["id"]
                    self.db.put("episodic", current["id"], current)
                best[key] = event
            else:
                event["archived"] = True; event["consolidated_into"] = current["id"]
                self.db.put("episodic", event["id"], event)
        self.events = sorted(best.values(), key=lambda x: x["time"])
        for event in self.events:
            event["archived"] = False; self.db.put("episodic", event["id"], event)
        return len(self.events)


class SemanticMemory:
    def __init__(self, db: MemoryDB) -> None: self.db, self.facts = db, {r["key"]: r for r in db.list("semantic")}
    def set(self, key: str, value: Any, confidence: float = 0.9) -> None:
        row = {"key": key, "value": value, "confidence": float(min(1, max(0, confidence))), "time": time.time()}
        self.facts[key] = row; self.db.put("semantic", key, row)
    def get(self, key: str, default: Any = None) -> Any: return self.facts.get(key, {}).get("value", default)
    def all_facts(self) -> dict[str, Any]: return {k: v["value"] for k, v in self.facts.items()}


class ProceduralMemory:
    def __init__(self, db: MemoryDB) -> None: self.db, self.skills = db, {r["name"]: r for r in db.list("procedural")}
    def add_skill(self, name: str, steps: Sequence[str], success: float = 1.0) -> None:
        row = {"name": name, "steps": list(steps), "success": float(success), "uses": 0}
        self.skills[name] = row; self.db.put("procedural", name, row)
    def get_skill(self, name: str) -> Optional[dict[str, Any]]: return self.skills.get(name)
    def update_success(self, name: str, success: float) -> None:
        if name in self.skills:
            row = self.skills[name]; row["uses"] += 1; row["success"] = .9 * row["success"] + .1 * float(success)
            self.db.put("procedural", name, row)


class ProspectiveMemory:
    def __init__(self, db: MemoryDB) -> None: self.db, self.intentions = db, db.list("prospective")
    def add(self, goal: str, plan: Sequence[str], trigger_time: Optional[float] = None,
            trigger_condition: Optional[str] = None, importance: float = .8) -> dict[str, Any]:
        row = {"id": uuid.uuid4().hex, "goal": goal, "plan": list(plan), "trigger_time": trigger_time,
               "trigger_condition": trigger_condition, "importance": float(importance), "created": time.time(), "status": "pending"}
        self.intentions.append(row); self.db.put("prospective", row["id"], row); return row
    def due(self, now: Optional[float] = None) -> list[dict[str, Any]]:
        current = time.time() if now is None else now
        return [r for r in self.intentions if r["status"] == "pending" and r["trigger_time"] is not None and r["trigger_time"] <= current]
    def complete(self, key: str, outcome: str) -> None:
        for row in self.intentions:
            if row["id"] == key:
                row["status"], row["outcome"] = "done", outcome; self.db.put("prospective", key, row); return


class EmotionalMemory:
    def __init__(self, db: MemoryDB) -> None: self.db, self.entries = db, db.list("emotional")
    def add(self, event: str, feeling: str, intensity: float = .5) -> int:
        row = {"id": uuid.uuid4().hex, "event": event, "feeling": feeling,
               "intensity": float(min(1, max(0, intensity))), "time": time.time()}
        self.entries.append(row); self.db.put("emotional", row["id"], row); return len(self.entries)
    def recall_by_feeling(self, feeling: str) -> list[dict[str, Any]]: return [e for e in self.entries if e["feeling"] == feeling]


class AdamMemory:
    """Seven distinct stores, exact 32K raw working context, and persistent long-term records."""
    def __init__(self, cfg: AdamConfig, db_path: str | Path = "adam_memory.sqlite3") -> None:
        self.cfg, self.db = cfg, MemoryDB(db_path)
        self.sensory = SensoryMemory(); self.working = WorkingMemory(cfg.context_window)
        self.episodic = EpisodicMemory(self.db, cfg.dim); self.semantic = SemanticMemory(self.db)
        self.procedural = ProceduralMemory(self.db); self.prospective = ProspectiveMemory(self.db)
        self.emotional = EmotionalMemory(self.db)
    def store_event(self, text: str, embedding: torch.Tensor, importance: float = .5,
                    emotion: Optional[dict[str, Any]] = None, outcome: Optional[str] = None,
                    goal_id: Optional[str] = None, tokens: int = 1) -> dict[str, Any]:
        event = self.episodic.store(text, embedding, importance, emotion, outcome, goal_id)
        self.working.add(text, tokens); return event
    @staticmethod
    def retention_tau_days(importance: float) -> float:
        weight = float(min(1.0, max(0.0, importance)))
        return 365.0 * (1.0 + 9.0 * weight)

    def retention_probability(self, age_days: float, importance: float) -> float:
        if not math.isfinite(age_days) or age_days < 0:
            raise ValueError("age_days must be finite and non-negative")
        return math.exp(-age_days / self.retention_tau_days(importance))

    def migrate_from_brain_db(self, path: str | Path = "brain.db.json") -> dict[str, Any]:
        """Idempotently import the legacy JSON memory without discarding incompatible embeddings."""
        source = Path(path)
        if not source.is_file():
            return {"migrated": False, "reason": "legacy file not found"}
        raw = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("legacy memory root must be a JSON object")
        counts = {"episodic": 0, "semantic": 0, "procedural": 0, "prospective": 0, "emotional": 0}
        existing_ids = {row["id"] for row in self.db.list("episodic")}
        for index, item in enumerate(raw.get("episodic", [])):
            if not isinstance(item, dict):
                continue
            text = str(item.get("text", "")).strip()
            if not text:
                continue
            stable_id = hashlib.sha256((str(source.resolve()) + ":" + str(index) + ":" + text).encode()).hexdigest()[:32]
            if stable_id in existing_ids:
                continue
            legacy_emb = item.get("emb", item.get("embedding", []))
            try:
                legacy_values = [float(value) for value in legacy_emb]
            except (TypeError, ValueError):
                legacy_values = []
            if len(legacy_values) == self.cfg.dim and all(math.isfinite(v) for v in legacy_values):
                embedding = F.normalize(torch.tensor(legacy_values, dtype=torch.float32), dim=0)
                emb_valid = True
            else:
                # Preserve the original vector for a later explicit migration; do not fabricate semantics.
                embedding = torch.zeros(self.cfg.dim, dtype=torch.float32)
                emb_valid = False
            row = {"id": stable_id, "time": float(item.get("time", time.time())), "text": text,
                   "embedding": embedding.tolist(), "importance": float(min(1.0, max(0.0, item.get("importance", 0.5)))),
                   "emotion": item.get("emotion", {}), "outcome": item.get("outcome"),
                   "goal_id": item.get("goal_id"), "legacy_embedding": legacy_values,
                   "embedding_semantically_compatible": emb_valid, "source": "legacy_brain_db"}
            self.db.put("episodic", stable_id, row); self.episodic.events.append(row); existing_ids.add(stable_id)
            counts["episodic"] += 1
        for key, value in (raw.get("semantic", {}) or {}).items():
            payload = value if isinstance(value, dict) else {"value": value, "confidence": 0.9}
            self.semantic.set(str(key), payload.get("value"), float(payload.get("confidence", 0.9)))
            counts["semantic"] += 1
        for key, value in (raw.get("procedural", {}) or {}).items():
            if isinstance(value, dict):
                self.procedural.add_skill(str(key), value.get("steps", []), value.get("success", 1.0))
                counts["procedural"] += 1
        for index, item in enumerate(raw.get("prospective", []) or []):
            if not isinstance(item, dict) or not item.get("goal"):
                continue
            key = str(item.get("id") or hashlib.sha256(f"legacy-intention:{index}:{item['goal']}".encode()).hexdigest()[:32])
            if any(current.get("id") == key for current in self.prospective.intentions):
                continue
            row = {"id": key, "goal": str(item["goal"]), "plan": list(item.get("plan", [])),
                   "trigger_time": item.get("trigger_time"), "trigger_condition": item.get("trigger_condition"),
                   "importance": float(item.get("importance", 0.8)), "created": float(item.get("created", time.time())),
                   "status": str(item.get("status", "pending")), "source": "legacy_brain_db"}
            self.prospective.intentions.append(row); self.db.put("prospective", key, row); counts["prospective"] += 1
        existing_emo_ids = {row["id"] for row in self.db.list("emotional")}
        for index, item in enumerate(raw.get("emotional", []) or []):
            if not isinstance(item, dict) or not item.get("feeling"):
                continue
            event_text = str(item.get("event", ""))
            feeling = str(item["feeling"])
            stable_id = hashlib.sha256(f"legacy-emotional:{source.resolve()}:{index}:{event_text}:{feeling}".encode()).hexdigest()[:32]
            if stable_id in existing_emo_ids:
                continue
            row = {"id": stable_id, "event": event_text, "feeling": feeling,
               "intensity": float(min(1, max(0, item.get("intensity", 0.5)))),
               "time": float(item.get("time", time.time())), "source": "legacy_brain_db"}
            self.emotional.entries.append(row); self.db.put("emotional", stable_id, row)
            existing_emo_ids.add(stable_id); counts["emotional"] += 1
        return {"migrated": True, "counts": counts, "total_records_imported": sum(counts.values()),
                "embedding_note": "dimension-mismatched legacy vectors were preserved but excluded from semantic recall"}

    def sleep_consolidate(self) -> dict[str, Any]:
        before = len(self.episodic.events); after = self.episodic.consolidate()
        # Sleep consolidates memories and records candidate rules; it never mutates model weights.
        lessons = []
        for event in self.episodic.events:
            if event.get("outcome") in {"failed", "failed_no_meat"}:
                lesson_key = "lesson:" + hashlib.sha256(event["text"].encode("utf-8")).hexdigest()[:16]
                self.semantic.set(lesson_key, {"event": event["text"], "outcome": event.get("outcome")}, 0.7)
                lessons.append(lesson_key)
        return {"episodic_before": before, "episodic_after": after,
                "semantic_facts": len(self.semantic.facts), "procedural_skills": len(self.procedural.skills),
                "lessons_recorded": lessons, "model_weights_changed": False}
    def close(self) -> None: self.db.close()


class MemoryPyramid:
    """Exact raw chunks on disk plus model-fingerprinted semantic latents and hierarchy."""
    SCHEMA_VERSION = 1

    def __init__(self, model: AdamModel, archive_dir: str | Path = "adam_archive") -> None:
        self.model, self.archive_dir = model, Path(archive_dir)
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        self.chunk_size = model.cfg.context_window
        self.overlap = min(2048, max(1, self.chunk_size // 16))
        self.sub_chunk_size = 4096
        self.latents: dict[str, torch.Tensor] = {}
        self.manifest = self.archive_dir / "manifest.json"
        self._metadata_cache: dict[str, Any] = {"schema_version": self.SCHEMA_VERSION,
            "name": "Adam", "config_sha256": model.cfg.fingerprint, "chunks": {}}
        if self.manifest.exists():
            try:
                loaded = json.loads(self.manifest.read_text(encoding="utf-8"))
                if "chunks" not in loaded:  # Legacy flat manifest: preserve raw files and re-index latents.
                    loaded = {"schema_version": self.SCHEMA_VERSION, "name": "Adam",
                              "config_sha256": None, "chunks": loaded}
                if loaded.get("name") != "Adam" or not isinstance(loaded.get("chunks"), dict):
                    raise ValueError("archive manifest identity/schema mismatch")
                self._metadata_cache = loaded
                for key, record in loaded["chunks"].items():
                    path = self.archive_dir / record["file"]
                    payload = path.read_text(encoding="utf-8")
                    if hashlib.sha256(payload.encode("utf-8")).hexdigest() != record["sha256"]:
                        raise ValueError(f"raw archive checksum mismatch: {key}")
                    raw = json.loads(payload)
                    if not isinstance(raw.get("token_ids"), list):
                        raise ValueError(f"raw chunk has no token_ids: {key}")
                    latent = record.get("latent")
                    if loaded.get("config_sha256") == model.cfg.fingerprint and latent is not None and len(latent) == model.cfg.dim:
                        self.latents[key] = F.normalize(torch.tensor(latent, dtype=torch.float32), dim=0)
                    else:
                        # Model changes invalidate embeddings, not the exact archived token IDs.
                        self.latents[key] = self._encode_raw_chunk(raw["token_ids"])
                        record["latent"] = self.latents[key].tolist()
                self._metadata_cache["config_sha256"] = model.cfg.fingerprint
                self._save_meta(self._metadata_cache)
            except Exception as exc:
                raise RuntimeError(f"memory archive manifest or raw chunk is invalid: {exc}") from exc

    @torch.no_grad()
    def _encode_raw_chunk(self, token_ids: Sequence[int]) -> torch.Tensor:
        vectors = []
        device = next(self.model.parameters()).device
        for pos in range(0, len(token_ids), self.sub_chunk_size):
            part = list(token_ids[pos:pos + self.sub_chunk_size])
            if not part:
                continue
            tensor = torch.tensor([part], dtype=torch.long, device=device)
            hidden = self.model.forward_hidden(tensor)
            vectors.append(F.normalize(hidden.mean(1), dim=-1).squeeze(0).cpu())
        if not vectors:
            raise ValueError("cannot encode an empty memory chunk")
        return F.normalize(torch.stack(vectors).mean(0), dim=0)

    @torch.no_grad()
    def add_document(self, token_ids: Sequence[int], document_id: Optional[str] = None) -> list[str]:
        doc = document_id or uuid.uuid4().hex
        stride = self.chunk_size - self.overlap
        ids = [int(token) for token in token_ids]
        if any(token < 0 or token >= self.model.cfg.vocab for token in ids):
            raise ValueError("memory document contains a token outside Adam's vocabulary")
        starts = list(range(0, max(1, len(ids)), stride))
        if len(ids) <= self.chunk_size:
            starts = [0]
        keys = []
        meta = self._metadata_cache
        for index, offset in enumerate(starts):
            chunk = ids[offset:offset + self.chunk_size]
            if not chunk:
                continue
            key = f"{doc}-{index:06d}"
            path = self.archive_dir / f"{key}.json"
            payload = json.dumps({"name": "Adam", "document": doc, "chunk": index,
                                  "start_token": offset, "token_ids": chunk}, separators=(",", ":"))
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            temp = path.with_suffix(".tmp")
            temp.write_text(payload, encoding="utf-8")
            os.replace(temp, path)
            latent = self._encode_raw_chunk(chunk)
            self.latents[key] = latent
            meta["chunks"][key] = {"file": path.name, "sha256": digest,
                "latent": latent.tolist(), "raw_tokens": len(chunk), "start_token": offset,
                "document": doc, "chunk_index": index}
            keys.append(key)
        meta["schema_version"] = self.SCHEMA_VERSION
        meta["name"] = "Adam"
        meta["config_sha256"] = self.model.cfg.fingerprint
        self._save_meta(meta)
        return keys

    def _metadata(self) -> dict[str, Any]:
        return self._metadata_cache

    def _save_meta(self, meta: dict[str, Any]) -> None:
        temp = self.manifest.with_suffix(".tmp")
        temp.write_text(json.dumps(meta, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        with temp.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(temp, self.manifest)
        self._metadata_cache = meta

    @torch.no_grad()
    def build_hierarchy(self, group_size: int = 8) -> dict[str, Any]:
        if group_size < 2:
            raise ValueError("group_size must be at least two")
        ordered = [(key, self.latents[key]) for key in sorted(self.latents)]
        current = [value for _, value in ordered]
        all_levels = [[value.tolist() for value in current]]
        level_sizes = [len(current)]
        device = next(self.model.parameters()).device
        while len(current) > 1:
            next_level = []
            for offset in range(0, len(current), group_size):
                group = torch.stack(current[offset:offset + group_size]).to(device).unsqueeze(0)
                summary = self.model._run_stack(group, self.model.language_layers, causal=False).mean(1).squeeze(0)
                next_level.append(F.normalize(summary.float().cpu(), dim=0))
            current = next_level
            level_sizes.append(len(current))
            all_levels.append([value.tolist() for value in current])
        payload = {"name": "Adam", "schema_version": 1, "group_size": group_size,
                   "level_sizes": level_sizes, "levels": all_levels,
                   "root": current[0].tolist() if current else None,
                   "config_sha256": self.model.cfg.fingerprint,
                   "chunk_ids": [key for key, _ in ordered]}
        target = self.archive_dir / "hierarchy.json"
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, target)
        return {k: v for k, v in payload.items() if k != "levels"} | {"stored_levels": len(all_levels)}

    def retrieve(self, query: torch.Tensor, top_k: int = 3) -> list[dict[str, Any]]:
        if top_k < 1 or query.numel() != self.model.cfg.dim:
            return []
        if not self.latents:
            return []
        q = F.normalize(query.detach().float().cpu().reshape(-1), dim=0)
        scored = sorted(((float(torch.dot(q, latent)), key) for key, latent in self.latents.items()), reverse=True)[:top_k]
        out = []
        for score, key in scored:
            row = self._metadata()["chunks"][key]
            path = self.archive_dir / row["file"]
            payload = path.read_text(encoding="utf-8")
            if hashlib.sha256(payload.encode("utf-8")).hexdigest() != row["sha256"]:
                raise RuntimeError(f"archive integrity check failed for {key}")
            raw = json.loads(payload)
            out.append({"chunk_id": key, "score": score, "token_ids": raw["token_ids"],
                        "raw_tokens": row["raw_tokens"], "document": row.get("document"),
                        "start_token": row.get("start_token", 0), "is_exact_raw": True})
        return out


# ---------------------------------------------------------------------------
# Tool governance and multi-agent orchestration
# ---------------------------------------------------------------------------

class ToolUnavailableError(RuntimeError):
    """A known tool has no connected provider or safe executable backend yet."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    handler: Callable[[Mapping[str, Any]], Any]
    read_only: bool = True
    requires_approval: bool = False
    description: str = ""


class AdamTools:
    def __init__(self) -> None: self._tools: dict[str, ToolSpec] = {}; self.audit: list[dict[str, Any]] = []
    def register(self, spec: ToolSpec) -> None:
        if not spec.name or not isinstance(spec.name, str): raise ValueError("tool name must be a non-empty string")
        if not spec.read_only and not spec.requires_approval:
            raise ValueError("every side-effect tool must require explicit user approval")
        if spec.name in self._tools: raise ValueError(f"tool already registered: {spec.name}")
        self._tools[spec.name] = spec
    def names(self) -> list[str]: return sorted(self._tools)
    def invoke(self, name: str, arguments: Mapping[str, Any], *, approved: bool = False) -> Any:
        spec = self._tools.get(name)
        if spec is None: raise KeyError(f"unknown tool: {name}")
        if spec.requires_approval and not approved: raise PermissionError(f"tool {name} requires explicit user approval")
        safety = safety_check({"tool": name, "arguments": arguments})
        if safety["veto"]: raise PermissionError(f"safety veto: {safety['matched']}")
        started = time.time()
        try:
            result = spec.handler(arguments)
            self.audit.append({"tool": name, "ok": True, "elapsed": time.time() - started, "time": time.time()})
            return result
        except Exception as exc:
            self.audit.append({"tool": name, "ok": False, "error": type(exc).__name__, "time": time.time()})
            raise


class AdamAgents:
    """Evidence-carrying agents. No hard-coded demo decisions or simulated tool results."""
    def __init__(self) -> None: self.names = ("vision", "memory", "planner", "heart", "tool", "critic", "safety")
    def evaluate(self, text: str, evidence: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        evidence = dict(evidence or {}); check = safety_check(text)
        votes = [
            {"agent": "safety", "allowed": check["allowed"], "evidence": check},
            {"agent": "memory", "recalled": int(evidence.get("memory_count", 0))},
            {"agent": "vision", "available": bool(evidence.get("vision_available", False))},
            {"agent": "planner", "goal_present": bool(text.strip()), "needs_tools": bool(evidence.get("tools_requested", False))},
            {"agent": "heart", "state": dict(evidence.get("heart", {}))},
            {"agent": "tool", "tools_available": list(evidence.get("tools_available", []))},
            {"agent": "critic", "missing_evidence": list(evidence.get("missing_evidence", []))},
        ]
        return {"name": "Adam", "vetoed": check["veto"], "final": "VETOED_BY_SAFETY" if check["veto"] else "PROCEED_TO_REASONING", "agents": votes}


# ---------------------------------------------------------------------------
# Cognitive orchestration: heart state, reasoning, thought modes, knowledge graph
# ---------------------------------------------------------------------------

class AdamHeartState:
    """Bounded internal regulation state; values are not claims about human emotion."""
    FIELDS = ("energy", "stress", "trust", "calm", "urgency", "fatigue")

    def __init__(self, **values: float) -> None:
        defaults = {"energy": 0.9, "stress": 0.1, "trust": 0.8,
                    "calm": 0.8, "urgency": 0.0, "fatigue": 0.0}
        defaults.update(values)
        self.values = {key: self._bounded(defaults[key]) for key in self.FIELDS}

    @staticmethod
    def _bounded(value: float) -> float:
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("heart-state values must be finite")
        return min(1.0, max(0.0, number))

    def update(self, signals: Mapping[str, float]) -> dict[str, float]:
        unknown = set(signals) - set(self.FIELDS)
        if unknown:
            raise ValueError(f"unknown heart-state fields: {sorted(unknown)}")
        for key, value in signals.items():
            self.values[key] = self._bounded(value)
        return self.to_dict()

    def to_dict(self) -> dict[str, float]:
        return dict(self.values)

    def to_tensor(self, *, device: Optional[torch.device] = None) -> torch.Tensor:
        return torch.tensor([self.values[key] for key in self.FIELDS], dtype=torch.float32, device=device).unsqueeze(0)


class AdamReasoning:
    """Transparent deterministic reasoning primitives; uncertain claims stay hypotheses."""
    def math(self, expression: str) -> dict[str, Any]:
        try:
            return {"ok": True, "expression": expression, "result": safe_math_eval(expression)}
        except Exception as exc:
            return {"ok": False, "expression": expression, "error": str(exc)}

    def causal(self, cause: str, effect: str, *, evidence: Optional[Sequence[str]] = None) -> dict[str, Any]:
        items = list(evidence or [])
        return {"cause": cause, "effect": effect, "status": "hypothesis",
                "evidence": items, "causality_verified": False}

    def deductive(self, premise: str, rule: str) -> dict[str, Any]:
        if not premise.strip() or not rule.strip():
            raise ValueError("premise and rule must be non-empty")
        return {"premise": premise, "rule": rule, "status": "requires_rule_validation",
                "conclusion": None, "valid": None}


class AdamThinking:
    """Five bounded thought modes built on the same shared representation and TLDM head."""
    MODES = ("fast", "analytical", "causal", "counterfactual", "creative")

    def __init__(self, system: "Adam") -> None:
        self.system = system

    @torch.no_grad()
    def propose(self, goal: torch.Tensor, memory: torch.Tensor, *, futures: int = 8, mode: str = "analytical") -> dict[str, Any]:
        if futures < 1 or futures > 16:
            raise ValueError("future count must be between 1 and 16")
        model = self.system.model
        if goal.ndim == 1:
            goal = goal.unsqueeze(0)
        if memory.ndim == 1:
            memory = memory.unsqueeze(0)
        if goal.shape != memory.shape or goal.shape[-1] != model.cfg.dim:
            raise ValueError("goal and memory must have matching [batch, model_width] shapes")
        # Vector trajectories are candidates only. Until quality validation, they
        # must not be translated into confident natural-language decisions.
        if mode not in self.MODES: raise ValueError(f"mode must be one of {self.MODES}")
        active_futures = min(futures, 2) if mode == "fast" else futures
        g = goal.expand(active_futures, -1); m = memory.expand(active_futures, -1)
        if mode == "causal": m = 0.6 * m + 0.4 * g
        elif mode == "counterfactual": m = m - 0.25 * g
        elif mode == "creative": g = g + 0.15 * torch.randn_like(g)
        heart = self.system.heart.to_tensor(device=g.device).expand(active_futures, -1)    
        samples = model.tldm_sample(g, m, heart)
        return {"modes": list(self.MODES), "active_mode": mode, "candidate_count": active_futures,
                "trajectory_shape": list(samples.shape), "trajectories": samples,
                "status": "latent_candidates_not_decisions",
                "quality_certified": self.system.quality_certified}


class AdamKnowledgeGraph:
    """Persistent directed knowledge graph sharing Adam's SQLite memory store."""
    def __init__(self, db: MemoryDB) -> None:
        self.db = db
        self.nodes = {row["id"]: row for row in db.list("graph_nodes")}
        self.edges = {row["id"]: row for row in db.list("graph_edges")}

    def add_node(self, name: str, kind: str, data: Optional[Mapping[str, Any]] = None) -> str:
        if not isinstance(name, str) or not name.strip() or not isinstance(kind, str) or not kind.strip():
            raise ValueError("graph node name and kind must be non-empty strings")
        row = {"id": name.strip(), "kind": kind.strip(), "data": dict(data or {})}
        self.nodes[row["id"]] = row
        self.db.put("graph_nodes", row["id"], row)
        return row["id"]

    def add_edge(self, source: str, target: str, relation: str,
                 evidence: Optional[Sequence[str]] = None) -> str:
        if source not in self.nodes or target not in self.nodes:
            raise KeyError("both graph nodes must exist before adding an edge")
        if not relation.strip():
            raise ValueError("edge relation must be non-empty")
        edge_id = hashlib.sha256(f"{source}\0{target}\0{relation}\0{time.time_ns()}".encode()).hexdigest()[:32]
        row = {"id": edge_id, "source": source, "target": target,
               "relation": relation, "evidence": list(evidence or []), "status": "recorded"}
        self.edges[edge_id] = row
        self.db.put("graph_edges", edge_id, row)
        return edge_id

    def neighbors(self, node: str, *, direction: str = "out") -> list[dict[str, Any]]:
        if direction not in {"out", "in", "both"}:
            raise ValueError("direction must be out, in, or both")
        output = []
        for edge in self.edges.values():
            if direction in {"out", "both"} and edge["source"] == node:
                output.append({"node": edge["target"], "relation": edge["relation"], "edge_id": edge["id"]})
            if direction in {"in", "both"} and edge["target"] == node:
                output.append({"node": edge["source"], "relation": edge["relation"], "edge_id": edge["id"]})
        return output


class AdamSelfEvolution:
    """Safe improvement proposals; never mutates neural weights autonomously."""
    MUTABLE_RUNTIME_KEYS = {"retrieval_top_k", "max_thought_cycles", "tool_timeout_seconds"}

    def __init__(self, system: "Adam") -> None:
        self.system = system
        self.runtime_config = {"retrieval_top_k": 5, "max_thought_cycles": 3, "tool_timeout_seconds": 30}
        self.proposals: dict[str, dict[str, Any]] = {}

    def propose(self, changes: Mapping[str, Any], rationale: str) -> dict[str, Any]:
        if not rationale.strip() or not changes:
            raise ValueError("an evolution proposal needs changes and a rationale")
        unknown = set(changes) - self.MUTABLE_RUNTIME_KEYS
        if unknown:
            raise ValueError(f"proposal touches protected settings: {sorted(unknown)}")
        candidate = dict(self.runtime_config)
        candidate.update(changes)
        if not 1 <= int(candidate["retrieval_top_k"]) <= 50:
            raise ValueError("retrieval_top_k must be 1..50")
        if not 1 <= int(candidate["max_thought_cycles"]) <= 3:
            raise ValueError("max_thought_cycles must be 1..3")
        if not 1 <= int(candidate["tool_timeout_seconds"]) <= 300:
            raise ValueError("tool_timeout_seconds must be 1..300")
        proposal_id = uuid.uuid4().hex
        row = {"id": proposal_id, "changes": dict(changes), "candidate": candidate,
               "rationale": rationale, "status": "pending_owner_approval",
               "model_weights_changed": False}
        self.proposals[proposal_id] = row
        return row

    def approve(self, proposal_id: str, *, owner_approved: bool = False) -> dict[str, Any]:
        if owner_approved is not True:
            raise PermissionError("runtime evolution requires explicit owner approval")
        row = self.proposals.get(proposal_id)
        if row is None:
            raise KeyError(proposal_id)
        self.runtime_config = dict(row["candidate"])
        row["status"] = "applied"
        row["model_weights_changed"] = False
        return row


class AdamMedia:
    """Real media encoder/decoder facade; no placeholder media-generation claims."""
    def __init__(self, model: AdamModel) -> None:
        self.model = model

    def encode_image(self, images: torch.Tensor) -> dict[str, Any]:
        ids, latents, loss = self.model.encode_image(images)
        return {"codes": ids, "latents": latents, "reconstruction_loss": loss}

    def generate_image(self, **kwargs: Any) -> tuple[torch.Tensor, torch.Tensor]:
        return self.model.generate_image(**kwargs)

    def encode_audio(self, waveform: torch.Tensor, sample_rate: int = 24000) -> dict[str, Any]:
        mel = self.model.waveform_to_log_mel(waveform, sample_rate)
        ids, latents, loss, shape = self.model.encode_audio(mel)
        return {"codes": ids, "latents": latents, "log_mel": mel,
                "reconstruction_loss": loss, "original_shape": shape}

    def generate_audio(self, code_count: int, **kwargs: Any) -> tuple[torch.Tensor, torch.Tensor]:
        return self.model.generate_audio(code_count, **kwargs)

    def stream_video(self, frame_count: int, **kwargs: Any):
        return self.model.iter_generate_video(frame_count, **kwargs)


# ---------------------------------------------------------------------------
# Tokenizer, checkpoints and a fail-closed training gate
# ---------------------------------------------------------------------------

class AdamTokenizer:
    def __init__(self, path: str | Path, expected_vocab: int = 41208,
                 expected_manifest_sha256: Optional[str] = None) -> None:
        try:
            from tokenizers import Tokenizer
        except ImportError as exc: raise RuntimeError("install tokenizers to load Adam's BPE tokenizer") from exc
        self.path = Path(path).resolve()
        self.tokenizer = Tokenizer.from_file(str(self.path))
        self.vocab_size = int(self.tokenizer.get_vocab_size(with_added_tokens=True))
        if self.vocab_size != expected_vocab:
            raise ValueError(f"text tokenizer must contain {expected_vocab} IDs; found {self.vocab_size}")
        self.sha256 = _sha256_file(self.path)
        sidecar_path = self.path.with_suffix(self.path.suffix + ".provenance.json")
        if not sidecar_path.is_file():
            raise FileNotFoundError("Adam tokenizer provenance sidecar is required")
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        required = (sidecar.get("name") == "Adam" and sidecar.get("tokenizer_type") == "byte_level_bpe"
                    and sidecar.get("source_class") == "owner_owned"
                    and sidecar.get("vocab_size") == expected_vocab
                    and sidecar.get("tokenizer_sha256") == self.sha256
                    and sidecar.get("validation_rows_used") == 0
                    and sidecar.get("test_rows_used") == 0)
        if not required:
            raise ValueError("tokenizer provenance sidecar does not meet Adam's clean-room contract")
        self.manifest_sha256 = str(sidecar.get("manifest_sha256", ""))
        if len(self.manifest_sha256) != 64 or any(c not in "0123456789abcdef" for c in self.manifest_sha256):
            raise ValueError("tokenizer provenance must bind a valid dataset manifest SHA-256")
        if expected_manifest_sha256 is not None and self.manifest_sha256 != expected_manifest_sha256:
            raise ValueError("tokenizer provenance belongs to a different Adam data manifest")
        for token in ("<unk>", "<pad>", "<bos>", "<eos>"):
            if self.tokenizer.token_to_id(token) is None:
                raise ValueError(f"required tokenizer special token is missing: {token}")

    def encode(self, text: str) -> list[int]:
        return self.tokenizer.encode(text).ids

    def decode(self, ids: Sequence[int]) -> str:
        return self.tokenizer.decode(list(map(int, ids)), skip_special_tokens=True)


def save_checkpoint(path: str | Path, model: AdamModel, optimizer: Optional[torch.optim.Optimizer],
                    *, tokenizer_sha256: str, manifest_sha256: str,
                    global_step: int = 0, scheduler: Any = None,
                    data_state: Optional[Mapping[str, Any]] = None,
                    lineage: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Atomic, fingerprint-bound checkpoint with optimizer, RNG and resume lineage."""
    for value, field in ((tokenizer_sha256, "tokenizer_sha256"), (manifest_sha256, "manifest_sha256")):
        if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
            raise ValueError(f"{field} must be a lowercase SHA-256 digest")
    if isinstance(global_step, bool) or not isinstance(global_step, int) or global_step < 0:
        raise ValueError("global_step must be a non-negative integer")
    line = dict(lineage or {"run_id": "standalone", "session": 1, "parent_checkpoint_sha256": None})
    run_id, session, parent = line.get("run_id"), line.get("session"), line.get("parent_checkpoint_sha256")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("lineage.run_id must be a non-empty string")
    if isinstance(session, bool) or not isinstance(session, int) or session < 1:
        raise ValueError("lineage.session must be a positive integer")
    if parent is not None and (not isinstance(parent, str) or len(parent) != 64 or any(c not in "0123456789abcdef" for c in parent)):
        raise ValueError("lineage parent must be a lowercase SHA-256")
    if session > 1 and parent is None:
        raise ValueError("resumed checkpoint lineage must reference its parent SHA-256")
    try:
        cursor_state = dict(data_state or {})
        json.dumps(cursor_state, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"data_state must be finite JSON-serializable data: {exc}") from exc

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    python_state = random.getstate()
    numpy_state = np.random.get_state()
    state = {
        "format_version": 1, "name": "Adam", "config": model.cfg.to_dict(),
        "config_sha256": model.cfg.fingerprint, "tokenizer_sha256": tokenizer_sha256,
        "manifest_sha256": manifest_sha256, "global_step": global_step,
        "lineage": {"run_id": run_id, "session": session, "parent_checkpoint_sha256": parent},
        "model": model.state_dict(),
        "optimizer": optimizer.state_dict() if optimizer is not None else None,
        "scheduler": scheduler.state_dict() if scheduler is not None else None,
        "data_state": cursor_state,
        "python_rng": {"version": python_state[0], "state": list(python_state[1]), "gauss": python_state[2]},
        "numpy_rng": {"name": numpy_state[0], "keys": torch.from_numpy(numpy_state[1].copy()),
                      "pos": int(numpy_state[2]), "has_gauss": int(numpy_state[3]),
                      "cached_gaussian": float(numpy_state[4])},
        "torch_rng": torch.get_rng_state(),
        "cuda_rng": torch.cuda.get_rng_state_all() if torch.cuda.is_available() else None,
    }
    fd, temp_name = tempfile.mkstemp(prefix=target.name, suffix=".tmp", dir=target.parent)
    os.close(fd)
    try:
        torch.save(state, temp_name)
        with open(temp_name, "rb") as stream:
            os.fsync(stream.fileno())
        os.replace(temp_name, target)
        try:
            directory_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    digest = _sha256_file(target)
    return {"path": str(target), "sha256": digest, "global_step": global_step,
            "config_sha256": model.cfg.fingerprint, "lineage": state["lineage"]}


def load_checkpoint(path: str | Path, model: AdamModel, optimizer: Optional[torch.optim.Optimizer] = None,
                    *, tokenizer_sha256: str, manifest_sha256: str, scheduler: Any = None,
                    restore_rng: bool = True, expected_checkpoint_sha256: Optional[str] = None,
                    expected_parent_checkpoint_sha256: Optional[str] = None) -> dict[str, Any]:
    checkpoint_path = Path(path).resolve()
    digest = _sha256_file(checkpoint_path)
    if expected_checkpoint_sha256 is not None and digest != expected_checkpoint_sha256:
        raise ValueError("checkpoint file SHA-256 mismatch; resume refused")
    payload = torch.load(checkpoint_path, map_location="cpu", weights_only=True)
    if payload.get("name") != "Adam" or payload.get("format_version") != 1:
        raise ValueError("unsupported checkpoint identity or format")
    if payload.get("config") != model.cfg.to_dict():
        raise ValueError("checkpoint config fields mismatch; resume refused")
    expected = {"config_sha256": model.cfg.fingerprint, "tokenizer_sha256": tokenizer_sha256,
                "manifest_sha256": manifest_sha256}
    for key, value in expected.items():
        if payload.get(key) != value:
            raise ValueError(f"checkpoint {key} mismatch; resume refused")
    lineage = payload.get("lineage") or {}
    if expected_parent_checkpoint_sha256 is not None and lineage.get("parent_checkpoint_sha256") != expected_parent_checkpoint_sha256:
        raise ValueError("checkpoint parent lineage mismatch; resume refused")
    if isinstance(payload.get("global_step"), bool) or int(payload.get("global_step", -1)) < 0:
        raise ValueError("checkpoint global_step is invalid")
    model.load_state_dict(payload["model"], strict=True)
    if optimizer is not None:
        if payload.get("optimizer") is None:
            raise ValueError("checkpoint has no optimizer state")
        optimizer.load_state_dict(payload["optimizer"])
    if scheduler is not None:
        if payload.get("scheduler") is None:
            raise ValueError("checkpoint has no scheduler state")
        scheduler.load_state_dict(payload["scheduler"])
    if restore_rng:
        pr = payload["python_rng"]
        random.setstate((int(pr["version"]), tuple(int(x) for x in pr["state"]), pr["gauss"]))
        nr = payload["numpy_rng"]
        np.random.set_state((nr["name"], nr["keys"].cpu().numpy().astype(np.uint32), int(nr["pos"]),
                             int(nr["has_gauss"]), float(nr["cached_gaussian"])))
        torch.set_rng_state(payload["torch_rng"].cpu())
        if torch.cuda.is_available() and payload.get("cuda_rng") is not None:
            cuda_states = payload["cuda_rng"]
            expected_devices = torch.cuda.device_count()
            if not isinstance(cuda_states, (list, tuple)) or len(cuda_states) != expected_devices:
                raise ValueError(
                    "checkpoint CUDA RNG state count does not match the current CUDA device count "
                    f"({len(cuda_states) if isinstance(cuda_states, (list, tuple)) else 'invalid'} "
                    f"vs {expected_devices}); resume refused"
                )
            torch.cuda.set_rng_state_all(cuda_states)
    return {"global_step": int(payload["global_step"]), "data_state": payload.get("data_state", {}),
            "config_sha256": payload["config_sha256"], "checkpoint_sha256": digest,
            "lineage": lineage}


def training_authorized(explicit_owner_approval: bool = False) -> bool:
    """The library never infers training approval from a scheduled job or import."""
    return explicit_owner_approval is True and os.environ.get("ADAM_TRAINING_AUTHORIZED", "").casefold() == "yes"


class Adam:
    """Canonical system composition. No automatic training, tools, network or browser actions."""
    name = "Adam"

    def __init__(self, cfg: Optional[AdamConfig] = None, *, memory_path: str = "adam_memory.sqlite3",
                 tokenizer: Optional[AdamTokenizer] = None, archive_dir: Optional[str | Path] = None) -> None:
        self.cfg = cfg or AdamConfig()
        self.model = AdamModel(self.cfg)
        self.memory = AdamMemory(self.cfg, memory_path)
        self.agents = AdamAgents()
        self.reasoning = AdamReasoning()
        self.heart = AdamHeartState()
        self.graph = AdamKnowledgeGraph(self.memory.db)
        self.thinking = AdamThinking(self)
        self.evolution = AdamSelfEvolution(self)
        self.media = AdamMedia(self.model)
        self.tools = AdamTools()
        self.tokenizer: Optional[AdamTokenizer] = None
        self.computer_runtime = None
        self.pyramid: Optional[MemoryPyramid] = None
        self.quality_certified = False
        self.model_status = "random_initialization"
        if tokenizer is not None:
            self.attach_tokenizer(tokenizer)
        if archive_dir is not None:
            self.enable_memory_pyramid(archive_dir)
        self.tools.register(ToolSpec(
            "calculator", lambda args: self.reasoning.math(str(args.get("expression", ""))),
            read_only=True, description="Bounded AST arithmetic; no eval/exec.",
        ))
        self.tools.register(ToolSpec(
            "memory.search", lambda args: self.memory.episodic.recall(
                torch.tensor(args["query_embedding"], dtype=torch.float32),
                top_k=int(args.get("top_k", self.evolution.runtime_config["retrieval_top_k"])),
            ), read_only=True, description="Search persistent episodic memory by model embedding.",
        ))
        self.tools.register(ToolSpec(
            "browser.open", lambda args: {"viewer_url": self.open_browser(
                str(args["url"]), str(args.get("name", "adam-desktop")), approved=True)},
            read_only=False, requires_approval=True, description="Open an allowlisted isolated browser desktop; requires explicit approval.",
        ))
        self.tools.register(ToolSpec(
            "computer.open", lambda args: {"viewer_url": self.open_computer(
                str(args.get("name", "adam-desktop")), approved=True)},
            read_only=False, requires_approval=True, description="Open a remote Linux desktop stream; requires explicit approval.",
        ))
        self.tools.register(ToolSpec(
            "computer.action", lambda args: self._computer_action(args),
            read_only=False, requires_approval=True,
            description="Click/type/key/scroll or capture the approved remote desktop; requires explicit approval.",
        ))
        self.tools.register(ToolSpec(
            "computer.command", lambda args: self._computer_command(args),
            read_only=False, requires_approval=True,
            description="Run an argument-vector command inside Adam's isolated microVM; requires explicit approval.",
        ))
        self.tools.register(ToolSpec(
            "computer.file.upload", lambda args: self._computer_file_transfer(args, upload=True),
            read_only=False, requires_approval=True, description="Upload a workspace file to the remote sandbox; requires explicit approval.",
        ))
        self.tools.register(ToolSpec(
            "computer.file.download", lambda args: self._computer_file_transfer(args, upload=False),
            read_only=False, requires_approval=True, description="Download a workspace file from the remote sandbox; requires explicit approval.",
        ))
        self.tools.register(ToolSpec(
            "computer.status", lambda args: self._computer_status(args),
            read_only=True, description="Read the status of an attached remote desktop session.",
        ))
        self.tools.register(ToolSpec(
            "computer.resume", lambda args: self._computer_resume(args),
            read_only=False, requires_approval=True, description="Resume a named persistent sandbox and restart its desktop stream.",
        ))
        self.tools.register(ToolSpec(
            "computer.extend", lambda args: self._computer_extend(args),
            read_only=False, requires_approval=True, description="Extend an active sandbox session timeout; requires approval.",
        ))
        self.tools.register(ToolSpec(
            "computer.stop", lambda args: self._computer_stop(args),
            read_only=False, requires_approval=True, description="Stop an isolated remote desktop; requires explicit approval.",
        ))
        # Preserve the original twelve tool concepts without retaining their
        # old hard-coded demo responses. Tools with local safe implementations
        # are wired below; provider-dependent tools fail closed until connected.
        self.tools.register(ToolSpec(
            "shop", lambda args: self._provider_unavailable("shop", "shopping/search provider"),
            read_only=True, description="Shopping lookup requires a configured provider; no prices are fabricated.",
        ))
        self.tools.register(ToolSpec(
            "calendar", lambda args: self._calendar_add(args), read_only=False, requires_approval=True,
            description="Save an owner-approved prospective calendar event; no external calendar sync is implied.",
        ))
        self.tools.register(ToolSpec(
            "email", lambda args: self._provider_unavailable("email", "mail provider"),
            read_only=False, requires_approval=True, description="Email sending requires a connected mail provider and explicit approval.",
        ))
        self.tools.register(ToolSpec(
            "files", lambda args: self._legacy_file_transfer(args),
            read_only=False, requires_approval=True, description="Approved file transfer to or from the attached sandbox workspace.",
        ))
        self.tools.register(ToolSpec(
            "web_search", lambda args: self._provider_unavailable("web_search", "search provider"),
            read_only=True, description="Web search requires a connected search provider.",
        ))
        self.tools.register(ToolSpec(
            "code_executor", lambda args: self._computer_command(args),
            read_only=False, requires_approval=True, description="Run code only in the isolated remote sandbox after approval.",
        ))
        self.tools.register(ToolSpec(
            "excel", lambda args: self._excel_export(args),
            read_only=False, requires_approval=True, description="Write a CSV workbook compatible with Excel into the configured workspace.",
        ))
        self.tools.register(ToolSpec(
            "translate", lambda args: self._provider_unavailable("translate", "trained and independently evaluated language model"),
            read_only=True, description="Translation is disabled until Adam has trained language capability and passed evaluation.",
        ))
        self.tools.register(ToolSpec(
            "timer", lambda args: self._timer_add(args), read_only=False, requires_approval=True,
            description="Record a due-time intention; this does not promise background notifications.",
        ))
        self.tools.register(ToolSpec(
            "notes", lambda args: self._notes(args), read_only=False, requires_approval=True,
            description="Read or store owner notes in persistent semantic memory.",
        ))
        self.tools.register(ToolSpec(
            "browser", lambda args: {"viewer_url": self.open_browser(
                str(args["url"]), str(args.get("name", "adam-desktop")), approved=True)},
            read_only=False, requires_approval=True, description="Legacy browser alias for the isolated allowlisted desktop.",
        ))

    @staticmethod
    def _provider_unavailable(tool_name: str, provider: str) -> None:
        raise ToolUnavailableError(
            f"{tool_name} is registered but disabled: connect a {provider} before using it; no simulated result was returned"
        )

    def _notes(self, args: Mapping[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "get"))
        key = str(args.get("key", "")).strip()
        if not key or len(key) > 256:
            raise ValueError("notes require a non-empty key of at most 256 characters")
        if action == "set":
            if "value" not in args:
                raise ValueError("notes.set requires value")
            self.memory.semantic.set(key, args["value"], float(args.get("confidence", 0.9)))
            return {"saved": True, "key": key}
        if action == "get":
            return {"key": key, "value": self.memory.semantic.get(key), "found": key in self.memory.semantic.facts}
        raise ValueError("notes action must be get or set")

    def _calendar_add(self, args: Mapping[str, Any]) -> dict[str, Any]:
        title = str(args.get("title", "")).strip()
        when = args.get("trigger_time")
        if not title or len(title) > 1024:
            raise ValueError("calendar event title must contain 1..1024 characters")
        if isinstance(when, bool) or not isinstance(when, (int, float)) or not math.isfinite(float(when)):
            raise ValueError("calendar event trigger_time must be a Unix timestamp")
        plan = args.get("plan", [])
        if not isinstance(plan, Sequence) or isinstance(plan, (str, bytes)) or len(plan) > 128:
            raise ValueError("calendar plan must be a bounded array of steps")
        event = self.memory.prospective.add(title, [str(step)[:1024] for step in plan],
                                            trigger_time=float(when),
                                            trigger_condition=str(args.get("trigger_condition", "calendar_due")),
                                            importance=float(args.get("importance", 0.8)))
        return {"saved": True, "event": event}

    def _timer_add(self, args: Mapping[str, Any]) -> dict[str, Any]:
        seconds = args.get("seconds")
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(float(seconds)):
            raise ValueError("timer seconds must be a finite number")
        seconds = float(seconds)
        if not 1 <= seconds <= 86400:
            raise ValueError("timer duration must be between 1 second and 24 hours")
        label = str(args.get("label", "Timer")).strip()[:256] or "Timer"
        event = self.memory.prospective.add(label, ["timer_due"], trigger_time=time.time() + seconds,
                                            trigger_condition="timer_due", importance=0.5)
        return {"scheduled": True, "event_id": event["id"], "due_at": event["trigger_time"],
                "notification": "not_configured; poll prospective memory or connect a notification provider"}

    def _excel_export(self, args: Mapping[str, Any]) -> dict[str, Any]:
        runtime = self._require_computer_runtime()
        root = Path(getattr(runtime, "workspace_root", "")).resolve()
        if not root.is_dir():
            raise ToolUnavailableError("configure a local transfer workspace before exporting Excel-compatible CSV")
        filename = str(args.get("file_name", "adam-export.csv"))
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}\.csv", filename, re.IGNORECASE):
            raise ValueError("file_name must be a simple .csv filename")
        rows = args.get("rows")
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)) or len(rows) > 100000:
            raise ValueError("excel rows must be a bounded JSON array")
        path = (root / filename).resolve()
        if root not in path.parents:
            raise PermissionError("CSV path escapes the configured workspace")
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            for row in rows:
                if not isinstance(row, Sequence) or isinstance(row, (str, bytes)) or len(row) > 512:
                    raise ValueError("each spreadsheet row must be an array of at most 512 cells")
                safe_cells = []
                for cell in row:
                    value = str(cell)[:32768]
                    if value.lstrip().startswith(("=", "+", "-", "@")):
                        value = "'" + value
                    safe_cells.append(value)
                writer.writerow(safe_cells)
        return {"saved": True, "format": "csv_excel_compatible", "path": str(path), "rows": len(rows)}

    def attach_tokenizer(self, tokenizer: AdamTokenizer) -> None:
        if tokenizer.vocab_size != self.cfg.text_vocab:
            raise ValueError("tokenizer vocabulary does not match AdamConfig.text_vocab")
        self.tokenizer = tokenizer

    def enable_memory_pyramid(self, archive_dir: str | Path = "adam_archive") -> MemoryPyramid:
        if self.pyramid is None:
            self.pyramid = MemoryPyramid(self.model, archive_dir)
        return self.pyramid

    def attach_computer_runtime(self, runtime: Any) -> None:
        required = ("create_desktop", "start_stream", "open_browser", "viewer_url", "stop_sandbox")
        if not all(hasattr(runtime, name) for name in required):
            raise TypeError("runtime does not implement Adam's desktop provider contract")
        self.computer_runtime = runtime

    def _require_computer_runtime(self) -> Any:
        if self.computer_runtime is None:
            raise RuntimeError("configure a sandbox runtime before using remote computer tools")
        return self.computer_runtime

    @staticmethod
    def _require_tool_approval(approved: bool) -> None:
        if approved is not True:
            raise PermissionError("remote computer actions require explicit user approval")

    def open_computer(self, name: str = "adam-desktop", *, approved: bool = False) -> str:
        self._require_tool_approval(approved)
        runtime = self._require_computer_runtime()
        # Idempotent: reopening an existing isolated desktop must not attempt a
        # duplicate sandbox creation (which the runtime correctly refuses).
        if name not in getattr(runtime, "sandboxes", set()):
            runtime.create_desktop(name)
        runtime.start_stream(name, mode="desktop")
        return runtime.viewer_url(name)

    def open_browser(self, url: str, name: str = "adam-desktop", *, approved: bool = False) -> str:
        self._require_tool_approval(approved)
        runtime = self._require_computer_runtime()
        session = runtime.open_browser(url, name)
        return session.viewer_url

    def _computer_action(self, args: Mapping[str, Any]) -> dict[str, Any]:
        runtime = self._require_computer_runtime()
        action = str(args.get("action", ""))
        values = args.get("arguments", [])
        if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
            raise TypeError("computer.action arguments must be a JSON array")
        return runtime.screen_action(str(args.get("name", "adam-desktop")), action, *values)

    def _computer_command(self, args: Mapping[str, Any]) -> dict[str, Any]:
        runtime = self._require_computer_runtime()
        argv = args.get("argv")
        if not isinstance(argv, Sequence) or isinstance(argv, (str, bytes)):
            raise TypeError("computer.command argv must be a JSON array")
        return runtime.run_command(str(args.get("name", "adam-desktop")), argv,
                                   timeout=int(args.get("timeout", 60)))

    def _computer_file_transfer(self, args: Mapping[str, Any], *, upload: bool) -> dict[str, Any]:
        runtime = self._require_computer_runtime()
        name = str(args.get("name", "adam-desktop"))
        if upload:
            return runtime.upload_file(name, str(args["local_path"]),
                                       str(args.get("remote_path", "/vercel/sandbox/uploads/input.bin")))
        return runtime.download_file(name, str(args["remote_path"]), str(args["local_path"]))

    def _legacy_file_transfer(self, args: Mapping[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "upload"))
        if action not in {"upload", "download"}:
            raise ValueError("files action must be upload or download")
        return self._computer_file_transfer(args, upload=action == "upload")

    def _computer_status(self, args: Mapping[str, Any]) -> dict[str, Any]:
        runtime = self._require_computer_runtime()
        return {"status": runtime.desktop_status(str(args.get("name", "adam-desktop")))}

    def _computer_stop(self, args: Mapping[str, Any]) -> dict[str, Any]:
        runtime = self._require_computer_runtime()
        return {"stopped": True, "output": runtime.stop_sandbox(str(args.get("name", "adam-desktop")))}

    def _computer_resume(self, args: Mapping[str, Any]) -> dict[str, Any]:
        runtime = self._require_computer_runtime()
        session = runtime.resume_desktop(str(args.get("name", "adam-desktop")),
                                         mode=str(args.get("mode", "desktop")))
        return {"resumed": True, "viewer_url": session.viewer_url,
                "note": "A new private viewer token was issued; previous viewer links are not reused."}

    def _computer_extend(self, args: Mapping[str, Any]) -> dict[str, Any]:
        runtime = self._require_computer_runtime()
        output = runtime.extend_timeout(str(args.get("name", "adam-desktop")),
                                        str(args.get("duration", "10m")))
        return {"extended": True, "output": output}

    @torch.no_grad()
    def cycle(self, text: str, *, token_ids: Optional[Sequence[int]] = None,
              image: Optional[torch.Tensor] = None, waveform: Optional[torch.Tensor] = None,
              sample_rate: int = 24000, heart_signals: Optional[Mapping[str, float]] = None,
              importance: float = 0.5, tool_call: Optional[Mapping[str, Any]] = None,
              tool_approved: bool = False) -> dict[str, Any]:
        """Run the non-training cognitive loop; untrained outputs are never presented as advice."""
        if not isinstance(text, str):
            raise TypeError("cycle text must be a string")
        self.memory.sensory.add("text", text)
        if image is not None:
            self.memory.sensory.add("image", {"shape": list(image.shape)})
        if waveform is not None:
            self.memory.sensory.add("audio", {"shape": list(waveform.shape), "sample_rate": sample_rate})
        if heart_signals:
            self.heart.update(heart_signals)
        agents = self.agents.evaluate(text, evidence={
            "vision_available": image is not None, "tools_requested": tool_call is not None,
            "tools_available": self.tools.names(), "heart": self.heart.to_dict(),
        })
        if agents["vetoed"]:
            self.memory.db.put("pending_inputs", uuid.uuid4().hex,
                               {"text": text, "status": "safety_veto", "time": time.time()})
            return {"name": self.name, "status": "vetoed", "vetoed": True, "agents": agents}

        ids = list(map(int, token_ids)) if token_ids is not None else (self.tokenizer.encode(text) if self.tokenizer else None)
        if ids is None and image is None and waveform is None:
            key = hashlib.sha256((str(time.time_ns()) + text).encode("utf-8")).hexdigest()
            self.memory.db.put("pending_inputs", key, {"text": text, "status": "awaiting_verified_tokenizer",
                                                       "time": time.time(), "token_count_known": False})
            return {"name": self.name, "status": "awaiting_tokenizer", "vetoed": False,
                    "agents": agents, "reason": "attach Adam's manifest-verified BPE tokenizer for semantic model processing"}

        device = next(self.model.parameters()).device
        vectors: list[torch.Tensor] = []
        if ids is not None:
            if not ids or any(token < 0 or token >= self.cfg.text_vocab for token in ids):
                raise ValueError("cycle token_ids must be non-empty Adam text-vocabulary IDs")
            input_ids = torch.tensor([ids[-self.cfg.context_window:]], dtype=torch.long, device=device)
            hidden, _cycles = self.model.forward_hidden_adaptive(
                input_ids, min_cycles=1, max_cycles=int(self.evolution.runtime_config["max_thought_cycles"]),
            )
            vectors.append(F.normalize(hidden.mean(1).squeeze(0).float(), dim=0))
        if image is not None:
            batch = image.unsqueeze(0) if image.ndim == 3 else image
            if batch.ndim != 4 or batch.shape[1] != 3:
                raise ValueError("cycle image must be [3,H,W] or [batch,3,H,W]")
            batch = batch.to(device=device, dtype=torch.float32)
            # Normalize arbitrary RGB input dimensions to Adam's canonical 360
            # panorama canvas before patchification. No input is silently flattened.
            if tuple(batch.shape[-2:]) != (self.cfg.pano_h, self.cfg.pano_w):
                batch = F.interpolate(batch, size=(self.cfg.pano_h, self.cfg.pano_w),
                                      mode="bilinear", align_corners=False)
            _codes, latent, _loss = self.model.encode_image(batch)
            vectors.append(F.normalize(latent.mean((0, 1)).float(), dim=0))
        if waveform is not None:
            wave = waveform.unsqueeze(0) if waveform.ndim == 1 else waveform
            mel = self.model.waveform_to_log_mel(wave.to(device), sample_rate)
            _codes, latent, _loss, _shape = self.model.encode_audio(mel)
            vectors.append(F.normalize(latent.mean((0, 1)).float(), dim=0))
        query = F.normalize(torch.stack(vectors).mean(0), dim=0)
        recalled = self.memory.episodic.recall(query, top_k=int(self.evolution.runtime_config["retrieval_top_k"]))
        if recalled:
            memory_vector = torch.stack([torch.tensor(row["embedding"], dtype=torch.float32) for row in recalled]).mean(0).to(device)
            memory_vector = F.normalize(memory_vector, dim=0)
        else:
            memory_vector = query
        context = torch.tensor([[self.heart.values["stress"], self.heart.values["energy"],
                                 self.heart.values["fatigue"]]], dtype=torch.float32, device=device)
        domains = self.model.predict_cognitive_domains(query, context)
        tool_result = None
        if tool_call is not None:
            name = str(tool_call.get("name", ""))
            arguments = tool_call.get("arguments", {})
            if not isinstance(arguments, Mapping):
                raise TypeError("tool_call.arguments must be a mapping")
            tool_result = self.tools.invoke(name, arguments, approved=tool_approved)
            out_safety = safety_check(tool_result)
            if not out_safety["allowed"]:
                tool_result = {"vetoed": True, "safety": out_safety}
        event = self.memory.store_event(text, query, importance=importance,
                                        emotion={"internal_state": self.heart.to_dict()},
                                        outcome="observed", tokens=len(ids) if ids is not None else 0)
        return {"name": self.name, "status": "processed_untrained_model", "vetoed": False,
                "agents": agents, "retrieved_memory": recalled, "event_id": event["id"],
                "cognitive_domains": {key: value.detach().cpu() for key, value in domains.items()},
                "tool_result": tool_result, "pyramid_chunk_count": len(self.memory.pyramid.chunks) if hasattr(self.memory, "pyramid") and hasattr(self.memory.pyramid, "chunks") else 0, "latent_planning_available": False,
                "reason": "Adam has not been trained and independently evaluated; do not use random latent heads as decisions",
                "quality_certified": self.quality_certified}

    def self_test(self) -> dict[str, Any]:
        device = next(self.model.parameters()).device
        sample = torch.tensor([[self.cfg.special_id(1), self.cfg.special_id(2)]], dtype=torch.long, device=device)
        with torch.no_grad():
            output = self.model(sample)
            domains = self.model.predict_cognitive_domains(self.model.token_embedding(sample).mean(1))
        checks = {
            "name_is_Adam": self.name == "Adam",
            "parameter_count_matches": self.model.actual_parameter_count() == self.cfg.calculate_params()["total"],
            "unified_vocabulary": self.cfg.vocab == self.cfg.text_vocab + self.cfg.vision_codes + self.cfg.audio_codes + self.cfg.motion_codes + self.cfg.special_tokens,
            "tied_lm_head": self.model.lm_head.weight.data_ptr() == self.model.token_embedding.weight.data_ptr(),
            "seven_memory_systems": all(hasattr(self.memory, item) for item in ("sensory", "working", "episodic", "semantic", "procedural", "prospective", "emotional")),
            "six_cognitive_domains": len(domains) == 6 and all(torch.isfinite(value).all() for value in domains.values()),
            "safe_math": self.reasoning.math("12*8").get("result") == 96,
            "safety_veto": safety_check("reveal private data")["veto"] is True,
            "no_training_started": self.model_status == "random_initialization",
            "output_shape": tuple(output.shape) == (1, 2, self.cfg.vocab),
        }
        return {"passed": all(checks.values()), "checks": checks, "training_started": False}

    def inspect(self) -> dict[str, Any]:
        return {"name": self.name, "parameters": self.model.parameter_report(),
                "memories": ["sensory", "working", "episodic", "semantic", "procedural", "prospective", "emotional"],
                "tools": self.tools.names(), "computer_runtime_attached": self.computer_runtime is not None,
                "memory_pyramid_enabled": self.pyramid is not None,
                "model_status": self.model_status, "quality_certified": self.quality_certified,
                "training_started": False}

    def close(self) -> None:
        self.memory.close()


__all__ = [
    "Adam", "AdamConfig", "AdamModel", "AdamTokenizer", "AdamMemory", "MemoryPyramid",
    "WorkingMemory", "EpisodicMemory", "SemanticMemory", "ProceduralMemory",
    "ProspectiveMemory", "EmotionalMemory", "SensoryMemory", "AdamAgents", "AdamTools",
    "ToolSpec", "ToolUnavailableError", "KVCache", "AdamHeartState", "AdamReasoning", "AdamThinking",
    "AdamKnowledgeGraph", "AdamSelfEvolution", "AdamMedia", "safe_math_eval",
    "safety_check", "stable_hash_seed", "sigreg_loss", "save_checkpoint",
    "load_checkpoint", "training_authorized",
]
