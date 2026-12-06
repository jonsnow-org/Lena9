"""Variable-resolution image codec primitives for the versioned OneCore v3 architecture.

These optional codec modules are experimental and are not registered in the canonical
OneCore V3 model/checkpoint. The active corrected-spec-3 path uses core.py's shared
patch encoder, quantizer and tied multimodal token embeddings. The pure patch-budget
helpers below do not add trainable parameters.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

import torch
from torch import nn
from torch.nn import functional as F


@dataclass(frozen=True)
class ImageEncoding:
    tokens: torch.Tensor
    grid_height: int
    grid_width: int
    image_height: int
    image_width: int


def image_dimensions_for_patch_budget(
    height: int, width: int, patch_size: int, max_patches: int,
) -> tuple[int, int]:
    """Return patch-aligned dimensions preserving aspect ratio within a token budget."""
    values = (height, width, patch_size, max_patches)
    if any(isinstance(value, bool) or not isinstance(value, int) for value in values):
        raise TypeError("image dimensions, patch_size and max_patches must be integers")
    if min(values) < 1:
        raise ValueError("image dimensions, patch_size and max_patches must be positive")
    grid_h = max(1, height // patch_size)
    grid_w = max(1, width // patch_size)
    if grid_h * grid_w > max_patches:
        scale = math.sqrt(max_patches / float(grid_h * grid_w))
        grid_h = max(1, int(math.floor(grid_h * scale)))
        grid_w = max(1, int(math.floor(grid_w * scale)))
        target_ratio = height / float(width)
        while grid_h * grid_w > max_patches:
            height_candidate_error = (
                abs(math.log(((grid_h - 1) / grid_w) / target_ratio))
                if grid_h > 1 else float("inf")
            )
            width_candidate_error = (
                abs(math.log((grid_h / (grid_w - 1)) / target_ratio))
                if grid_w > 1 else float("inf")
            )
            if height_candidate_error == float("inf") and width_candidate_error == float("inf"):
                raise RuntimeError("unable to fit one image patch within a positive budget")
            if height_candidate_error <= width_candidate_error:
                grid_h -= 1
            else:
                grid_w -= 1
    return grid_h * patch_size, grid_w * patch_size


def fit_images_to_patch_budget(
    images: torch.Tensor, patch_size: int, max_patches: int,
) -> torch.Tensor:
    """Resize BCHW RGB tensors only when needed, keeping aspect ratio and patch budget."""
    if images.ndim != 4 or images.shape[1] != 3:
        raise ValueError("images must have shape [batch, 3, height, width]")
    target_h, target_w = image_dimensions_for_patch_budget(
        int(images.shape[-2]), int(images.shape[-1]), patch_size, max_patches
    )
    if (target_h, target_w) == tuple(images.shape[-2:]):
        return images
    return F.interpolate(
        images, size=(target_h, target_w), mode="bicubic",
        align_corners=False, antialias=True,
    )


def _sincos_2d(height: int, width: int, dim: int, *, device: torch.device,
               dtype: torch.dtype) -> torch.Tensor:
    if dim % 4:
        raise ValueError("image token width must be divisible by four for 2-D positions")
    quarter = dim // 4
    frequency = torch.exp(
        torch.arange(quarter, device=device, dtype=torch.float32)
        * (-torch.log(torch.tensor(10_000.0, device=device)) / max(quarter - 1, 1))
    )
    y = torch.linspace(-1.0, 1.0, height, device=device)
    x = torch.linspace(-1.0, 1.0, width, device=device)
    yy, xx = torch.meshgrid(y, x, indexing="ij")
    y_phase = yy.reshape(-1, 1) * frequency.reshape(1, -1)
    x_phase = xx.reshape(-1, 1) * frequency.reshape(1, -1)
    return torch.cat(
        (y_phase.sin(), y_phase.cos(), x_phase.sin(), x_phase.cos()), dim=-1
    ).to(dtype=dtype)


class VariableResolutionImageCodec(nn.Module):
    """Patch-latent image codec that accepts any divisible H×W without resizing."""

    def __init__(self, width: int = 512, patch_size: int = 16) -> None:
        super().__init__()
        if width < 4 or width % 4:
            raise ValueError("width must be >=4 and divisible by four")
        if patch_size < 2:
            raise ValueError("patch_size must be >=2")
        self.width = width
        self.patch_size = patch_size
        self.encoder = nn.Conv2d(3, width, kernel_size=patch_size, stride=patch_size)
        self.decoder = nn.ConvTranspose2d(
            width, 3, kernel_size=patch_size, stride=patch_size
        )
        self.encoder_norm = nn.LayerNorm(width)

    def encode(self, images: torch.Tensor) -> ImageEncoding:
        if images.ndim != 4 or images.shape[1] != 3:
            raise ValueError("images must have shape [batch, 3, height, width]")
        _, _, height, width = images.shape
        if height < self.patch_size or width < self.patch_size:
            raise ValueError("image dimensions must be at least one patch")
        padded_height = ((height + self.patch_size - 1) // self.patch_size) * self.patch_size
        padded_width = ((width + self.patch_size - 1) // self.patch_size) * self.patch_size
        padded = F.pad(images, (0, padded_width - width, 0, padded_height - height))
        features = self.encoder(padded)
        grid_height, grid_width = features.shape[-2:]
        tokens = features.flatten(2).transpose(1, 2)
        positions = _sincos_2d(
            grid_height, grid_width, self.width,
            device=tokens.device, dtype=tokens.dtype,
        )
        tokens = self.encoder_norm(tokens + positions.unsqueeze(0))
        return ImageEncoding(tokens, grid_height, grid_width, height, width)

    def decode(self, encoding: ImageEncoding | torch.Tensor, *,
               grid_height: int | None = None, grid_width: int | None = None) -> torch.Tensor:
        if isinstance(encoding, ImageEncoding):
            tokens = encoding.tokens
            grid_height, grid_width = encoding.grid_height, encoding.grid_width
        else:
            tokens = encoding
        if tokens.ndim != 3 or grid_height is None or grid_width is None:
            raise ValueError("decode requires [B,N,D] tokens and explicit patch-grid dimensions")
        if tokens.shape[1] != grid_height * grid_width or tokens.shape[2] != self.width:
            raise ValueError("token shape does not match the supplied patch grid")
        features = tokens.transpose(1, 2).reshape(
            tokens.shape[0], self.width, grid_height, grid_width
        )
        decoded = self.decoder(features)
        if isinstance(encoding, ImageEncoding):
            decoded = decoded[..., :encoding.image_height, :encoding.image_width]
        return decoded

    def forward(self, images: torch.Tensor) -> tuple[torch.Tensor, ImageEncoding]:
        encoded = self.encode(images)
        return self.decode(encoded), encoded
