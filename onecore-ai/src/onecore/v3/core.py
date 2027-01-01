from __future__ import annotations

import math
from typing import TYPE_CHECKING, Iterable

import torch
from torch import nn
from torch.nn import functional as F

if TYPE_CHECKING:
    from .config import V3Config

# Special-token offsets in the model's single vocabulary.
BOS, EOS, PAD = 0, 1, 2
IMAGE_START, IMAGE_END = 3, 4
AUDIO_START, AUDIO_END = 5, 6
VIDEO_START, VIDEO_FRAME, VIDEO_END = 7, 8, 9
TOOL_START, TOOL_END, TURN_START, TURN_END = 10, 11, 12, 13
TEXT_START, ANSWER_START, NO_ANSWER, MOTION_START, MASK = 14, 15, 16, 17, 18


def patchify(images: torch.Tensor, patch_size: int) -> torch.Tensor:
    """Convert BCHW RGB images into B,N,(P*P*C) non-overlapping patches."""
    if images.ndim != 4 or images.shape[1] != 3:
        raise ValueError("images must have shape [batch, 3, height, width]")
    b, c, h, w = images.shape
    if h % patch_size or w % patch_size:
        raise ValueError("image dimensions must be divisible by patch_size")
    p = patch_size
    return images.reshape(b, c, h // p, p, w // p, p).permute(0, 2, 4, 3, 5, 1).reshape(
        b, (h // p) * (w // p), p * p * c
    )


def unpatchify(patches: torch.Tensor, height: int, width: int, patch_size: int) -> torch.Tensor:
    b, n, d = patches.shape
    p = patch_size
    channels = d // (p * p)
    if d != p * p * channels or n != (height // p) * (width // p):
        raise ValueError("patch tensor shape does not match requested image dimensions")
    return patches.reshape(b, height // p, width // p, p, p, channels).permute(
        0, 5, 1, 3, 2, 4
    ).reshape(b, channels, height, width)



class RMSNorm(nn.Module):
    def __init__(self, width: int, eps: float = 1e-6) -> None:
        super().__init__()
        self.weight = nn.Parameter(torch.ones(width))
        self.eps = eps

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        normed = x.float() * torch.rsqrt(x.float().pow(2).mean(dim=-1, keepdim=True) + self.eps)
        return normed.to(x.dtype) * self.weight


class SharedAttention(nn.Module):
    def __init__(self, cfg: V3Config) -> None:
        super().__init__()
        self.heads = cfg.attention_heads
        self.head_dim = cfg.width // cfg.attention_heads
        self.qkv = nn.Linear(cfg.width, 3 * cfg.width, bias=False)
        self.out = nn.Linear(cfg.width, cfg.width, bias=False)
        self.dropout = cfg.dropout

    def forward(self, x: torch.Tensor, causal: bool) -> torch.Tensor:
        b, t, width = x.shape
        q, k, v = self.qkv(x).view(b, t, 3, self.heads, self.head_dim).unbind(dim=2)
        q, k, v = (z.transpose(1, 2) for z in (q, k, v))
        y = F.scaled_dot_product_attention(
            q, k, v, is_causal=causal,
            dropout_p=self.dropout if self.training else 0.0,
        )
        return self.out(y.transpose(1, 2).contiguous().view(b, t, width))


class SwiGLU(nn.Module):
    def __init__(self, width: int) -> None:
        super().__init__()
        hidden = int(width * 8 / 3)
        self.gate = nn.Linear(width, hidden, bias=False)
        self.up = nn.Linear(width, hidden, bias=False)
        self.down = nn.Linear(hidden, width, bias=False)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.down(F.silu(self.gate(x)) * self.up(x))


class RecurrentBlock(nn.Module):
    """A block whose weights are reused at every recurrent reasoning cycle."""
    def __init__(self, cfg: V3Config) -> None:
        super().__init__()
        self.norm1 = RMSNorm(cfg.width)
        self.attn = SharedAttention(cfg)
        self.norm2 = RMSNorm(cfg.width)
        self.mlp = SwiGLU(cfg.width)

    def forward(self, x: torch.Tensor, causal: bool) -> torch.Tensor:
        x = x + self.attn(self.norm1(x), causal=causal)
        x = x + self.mlp(self.norm2(x))
        return x


class VectorQuantizer:
    """Straight-through nearest-neighbour quantization against a slice of shared token embeddings."""
    def __init__(self, owner: "OneCoreV3", offset: int, count: int) -> None:
        self.owner = owner
        self.offset = offset
        self.count = count

    def forward(self, features: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        codebook = self.owner.token_embedding.weight[self.offset:self.offset + self.count]
        flat = features.reshape(-1, features.shape[-1]).float()
        cb = codebook.float()
        distances = (
            flat.pow(2).sum(dim=1, keepdim=True)
            - 2 * flat @ cb.t()
            + cb.pow(2).sum(dim=1).unsqueeze(0)
        )
        local_ids = distances.argmin(dim=-1).view(features.shape[:-1])
        ids = local_ids + self.offset
        quantized = F.embedding(ids, self.owner.token_embedding.weight)
        commitment = F.mse_loss(features.float(), quantized.detach().float())
        codebook_loss = F.mse_loss(quantized.float(), features.detach().float())
        straight_through = features + (quantized - features).detach()
        return ids, straight_through, commitment + 0.25 * codebook_loss

    def __call__(self, features: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        # Deliberately not an nn.Module: it references the owner's shared embedding
        # table, so registering the owner as a child would create a module cycle.
        return self.forward(features)


class OneCoreV3(nn.Module):
    """One randomly initialized, shared-weight, recurrent multimodal model.

    Text, image, audio, video-motion and tool/action symbols share one
    vocabulary, embedding table, recurrent Transformer core and LM head.
    Every trainable front-end/decoder is part of this same checkpoint.
    """
    def __init__(self, cfg: V3Config) -> None:
        super().__init__()
        self.cfg = cfg
        self.token_embedding = nn.Embedding(cfg.vocab_size, cfg.width)
        self.position_embedding = nn.Embedding(cfg.max_sequence_length, cfg.width)
        self.modality_embedding = nn.Embedding(5, cfg.width)
        self.cycle_embedding = nn.Embedding(cfg.recurrent_cycles, cfg.width)
        self.blocks = nn.ModuleList([RecurrentBlock(cfg) for _ in range(cfg.unique_blocks)])
        self.final_norm = RMSNorm(cfg.width)
        self.lm_head = nn.Linear(cfg.width, cfg.vocab_size, bias=False)
        self.lm_head.weight = self.token_embedding.weight

        patch_dim = cfg.patch_size * cfg.patch_size * 3
        self.image_encoder = nn.Linear(patch_dim, cfg.width)
        self.image_decoder = nn.Linear(cfg.width, patch_dim)
        self.audio_encoder = nn.Linear(cfg.audio_token_dim, cfg.width)
        self.audio_decoder = nn.Linear(cfg.width, cfg.audio_token_dim)
        self.motion_encoder = nn.Linear(patch_dim, cfg.width)
        self.motion_decoder = nn.Linear(cfg.width, patch_dim)
        self.halt_head = nn.Linear(cfg.width, 1)

        self.vision_quantizer = VectorQuantizer(self, cfg.vision_start, cfg.vision_codebook_size)
        self.audio_quantizer = VectorQuantizer(self, cfg.audio_start, cfg.audio_codebook_size)
        self.motion_quantizer = VectorQuantizer(self, cfg.motion_start, cfg.motion_codebook_size)

        nn.init.normal_(self.token_embedding.weight, mean=0.0, std=0.02)
        nn.init.normal_(self.position_embedding.weight, mean=0.0, std=0.01)
        nn.init.normal_(self.modality_embedding.weight, mean=0.0, std=0.01)
        nn.init.normal_(self.cycle_embedding.weight, mean=0.0, std=0.01)
        # Explicitly tied after initialization; no separate output parameter exists.
        self.lm_head.weight = self.token_embedding.weight

    def count_parameters(self) -> int:
        return sum(p.numel() for p in self.parameters() if p.requires_grad)

    @torch.no_grad()
    def initialize_codebook(self, features: torch.Tensor, offset: int, count: int,
                            iterations: int = 8, seed: int = 0) -> None:
        """Initialize a modality codebook from this model's own random-init encoder features.

        This is activation-based codebook seeding, not imported/pretrained weights.
        It prevents the scale mismatch between random embedding rows and encoder
        activations from collapsing every patch onto a tiny subset of codes.
        """
        if iterations < 1:
            raise ValueError("iterations must be positive")
        vectors = features.detach().reshape(-1, self.cfg.width).float()
        if vectors.shape[0] == 0:
            raise ValueError("cannot initialize a codebook from zero feature vectors")
        generator = torch.Generator(device=vectors.device).manual_seed(seed)
        if vectors.shape[0] >= count:
            indices = torch.randperm(vectors.shape[0], generator=generator, device=vectors.device)[:count]
            centers = vectors[indices].clone()
        else:
            indices = torch.randint(vectors.shape[0], (count,), generator=generator, device=vectors.device)
            centers = vectors[indices].clone()
            centers = centers + torch.randn(centers.shape, generator=generator, device=vectors.device) * (
                vectors.std().clamp_min(1e-4) * 0.01
            )
        for _ in range(iterations):
            distances = (
                vectors.square().sum(dim=1, keepdim=True)
                - 2.0 * vectors @ centers.t()
                + centers.square().sum(dim=1).unsqueeze(0)
            )
            assignments = distances.argmin(dim=1)
            sums = torch.zeros_like(centers)
            sums.index_add_(0, assignments, vectors)
            cluster_counts = torch.bincount(assignments, minlength=count).to(vectors.device)
            nonempty = cluster_counts > 0
            centers[nonempty] = sums[nonempty] / cluster_counts[nonempty].unsqueeze(1)
            if (~nonempty).any():
                replacement = torch.randint(
                    vectors.shape[0], ((~nonempty).sum().item(),),
                    generator=generator, device=vectors.device,
                )
                centers[~nonempty] = vectors[replacement]
        self.token_embedding.weight[offset:offset + count].copy_(
            centers.to(self.token_embedding.weight.dtype)
        )

    @torch.no_grad()
    def codebook_usage(self, features: torch.Tensor, offset: int, count: int) -> dict[str, int | float]:
        ids, _, _ = VectorQuantizer(self, offset, count).forward(features)
        used = int(torch.unique(ids).numel())
        return {"used_codes": used, "total_codes": count, "usage_fraction": used / count}

    def _modality_ids(self, ids: torch.Tensor) -> torch.Tensor:
        result = torch.zeros_like(ids)
        result = torch.where((ids >= self.cfg.vision_start) & (ids < self.cfg.audio_start), 1, result)
        result = torch.where((ids >= self.cfg.audio_start) & (ids < self.cfg.motion_start), 2, result)
        result = torch.where((ids >= self.cfg.motion_start) & (ids < self.cfg.special_start), 3, result)
        special = ids >= self.cfg.special_start
        result = torch.where(special, 4, result)
        return result.long()

    def forward_hidden(self, ids: torch.Tensor, causal: bool = True) -> torch.Tensor:
        if ids.ndim != 2:
            raise ValueError("token ids must have shape [batch, sequence]")
        if ids.shape[1] > self.cfg.max_sequence_length:
            raise ValueError("sequence exceeds configured maximum length")
        if ids.min().item() < 0 or ids.max().item() >= self.cfg.vocab_size:
            raise ValueError("token id outside configured vocabulary")
        positions = torch.arange(ids.shape[1], device=ids.device).unsqueeze(0)
        x = self.token_embedding(ids) + self.position_embedding(positions)
        x = x + self.modality_embedding(self._modality_ids(ids))
        for cycle in range(self.cfg.recurrent_cycles):
            x = x + self.cycle_embedding.weight[cycle].view(1, 1, -1)
            for block in self.blocks:
                x = block(x, causal=causal)
        return self.final_norm(x)

    def compress_to_latents(self, hidden: torch.Tensor, latent_slots: int = 16) -> torch.Tensor:
        """Compress this model's own token states into a short latent sequence.

        Adaptive pooling is deliberately parameter-free: the compressor uses
        OneCoreV3's learned token/modality embeddings rather than a donor encoder
        or a separately trained adapter.
        """
        if hidden.ndim != 3 or hidden.shape[1] < 1:
            raise ValueError("hidden states must have shape [batch, sequence, width]")
        if latent_slots < 1:
            raise ValueError("latent_slots must be positive")
        slots = min(int(latent_slots), hidden.shape[1])
        return F.adaptive_avg_pool1d(hidden.transpose(1, 2), slots).transpose(1, 2)

    def think_in_latents(self, latents: torch.Tensor) -> torch.Tensor:
        """Run latent reasoning through OneCoreV3's shared recurrent blocks."""
        if latents.ndim != 3 or latents.shape[-1] != self.cfg.width:
            raise ValueError("latents must have shape [batch, slots, model_width]")
        thought = latents
        for cycle in range(self.cfg.recurrent_cycles):
            thought = thought + self.cycle_embedding.weight[cycle].view(1, 1, -1)
            for block in self.blocks:
                thought = block(thought, causal=False)
        return thought

    def forward_tldm_hidden(self, ids: torch.Tensor, latent_slots: int = 16) -> torch.Tensor:
        """Native OneCoreV3 latent-compression / latent-thinking / block-writer path.

        The compressor, thinker and writer are not separate heads. They reuse
        this OneCoreV3 instance's embeddings, recurrent blocks, final norm and
        tied LM head. Bidirectional attention is safe here because diffusion
        targets are explicitly masked before this method is called.
        """
        if ids.ndim != 2 or ids.shape[1] < 1:
            raise ValueError("token ids must have shape [batch, non-empty sequence]")
        if ids.shape[1] > self.cfg.max_sequence_length:
            raise ValueError("sequence exceeds configured maximum length")
        if ids.min().item() < 0 or ids.max().item() >= self.cfg.vocab_size:
            raise ValueError("token id outside configured vocabulary")

        positions = torch.arange(ids.shape[1], device=ids.device).unsqueeze(0)
        token_states = self.token_embedding(ids) + self.position_embedding(positions)
        token_states = token_states + self.modality_embedding(self._modality_ids(ids))

        latents = self.compress_to_latents(token_states, latent_slots=latent_slots)
        latents = self.think_in_latents(latents)
        latent_context = F.interpolate(
            latents.transpose(1, 2),
            size=token_states.shape[1],
            mode="linear",
            align_corners=False,
        ).transpose(1, 2)
        writer_states = token_states + latent_context

        # The diffusion writer is the same recurrent OneCoreV3 body, now allowed
        # to attend across the masked block and the visible context.
        for cycle in range(self.cfg.recurrent_cycles):
            writer_states = writer_states + self.cycle_embedding.weight[cycle].view(1, 1, -1)
            for block in self.blocks:
                writer_states = block(writer_states, causal=False)
        return self.final_norm(writer_states)

    def forward_tldm(self, ids: torch.Tensor, latent_slots: int = 16) -> torch.Tensor:
        """Predict masked shared-vocabulary tokens from native latent context."""
        return self.lm_head(self.forward_tldm_hidden(ids, latent_slots=latent_slots))

    def forward_text(self, ids: torch.Tensor) -> torch.Tensor:
        return self.forward(ids, causal=True)

    def forward_image(self, images: torch.Tensor):
        from types import SimpleNamespace
        images = F.interpolate(images.float(), size=(self.cfg.image_size, self.cfg.image_size), mode="bilinear", align_corners=False)
        ids, latents, qloss = self.encode_image(images)
        reconstruction = self.decode_image_latents(latents)
        return reconstruction, SimpleNamespace(tokens=ids, quantized=latents, commitment_loss=qloss)

    def _waveform_to_log_mel(self, waveform: torch.Tensor, sample_rate: int) -> torch.Tensor:
        if sample_rate != self.cfg.audio_sample_rate:
            raise ValueError(
                f"audio must be normalized to 24 kHz ({self.cfg.audio_sample_rate} Hz)"
            )
        if waveform.ndim == 3:
            waveform = waveform.mean(dim=1)
        elif waveform.ndim != 2:
            raise ValueError("waveform must have shape [batch, samples] or [batch, channels, samples]")
        waveform = waveform.float()
        n_fft, hop = 400, 160
        window = torch.hann_window(n_fft, device=waveform.device, dtype=waveform.dtype)
        spectrum = torch.stft(waveform, n_fft=n_fft, hop_length=hop, win_length=n_fft,
                              window=window, center=True, pad_mode="constant",
                              return_complex=True)
        power = spectrum.abs().square()
        frequencies = torch.linspace(0, sample_rate / 2, power.shape[1], device=waveform.device)
        mel_min, mel_max = 2595.0 * torch.log10(torch.tensor(1.0, device=waveform.device) + 0.0), 2595.0 * torch.log10(torch.tensor(1.0 + (sample_rate / 2) / 700.0, device=waveform.device))
        mel_points = torch.linspace(float(mel_min), float(mel_max), self.cfg.audio_bins + 2, device=waveform.device)
        hz_points = 700.0 * (torch.pow(10.0, mel_points / 2595.0) - 1.0)
        filters = []
        for index in range(self.cfg.audio_bins):
            left, center, right = hz_points[index:index + 3]
            rising = (frequencies - left) / (center - left).clamp_min(1e-6)
            falling = (right - frequencies) / (right - center).clamp_min(1e-6)
            filters.append(torch.minimum(rising, falling).clamp(0.0, 1.0))
        bank = torch.stack(filters, dim=0)
        mel_power = torch.einsum("mf,bft->btm", bank, power)
        return torch.log(mel_power.clamp_min(1e-6))

    def forward_audio(self, waveform: torch.Tensor, sample_rate: int):
        from types import SimpleNamespace
        mel = self._waveform_to_log_mel(waveform, sample_rate)
        ids, latents, qloss = self.encode_audio(mel)
        reconstruction = self.decode_audio_latents(latents).reshape(mel.shape[0], -1, self.cfg.audio_bins)
        reconstruction = F.interpolate(reconstruction.transpose(1, 2), size=mel.shape[1], mode="linear", align_corners=False).transpose(1, 2)
        return reconstruction, SimpleNamespace(tokens=ids, quantized=latents, commitment_loss=qloss)

    def forward_video_chunks(self, frames: torch.Tensor, timestamps: torch.Tensor | None = None,
                             frame_chunk_size: int = 4):
        if frames.ndim != 5 or frames.shape[1] < 1 or frames.shape[1] > self.cfg.max_video_frames:
            raise ValueError(f"video must contain 1..{self.cfg.max_video_frames} frames")
        if frame_chunk_size < 1:
            raise ValueError("frame_chunk_size must be positive")
        batch, count = frames.shape[:2]
        for start in range(0, count, frame_chunk_size):
            chunk = frames[:, start:start + frame_chunk_size].flatten(0, 1)
            chunk = F.interpolate(chunk.float(), size=(self.cfg.image_size, self.cfg.image_size), mode="bilinear", align_corners=False)
            _ids, latents, _qloss = self.encode_image(chunk)
            reconstruction = self.decode_image_latents(latents)
            yield reconstruction.reshape(batch, -1, 3, self.cfg.image_size, self.cfg.image_size)

    @torch.no_grad()
    def generate_tldm(self, context_ids: torch.Tensor, block_size: int = 32,
                      diffusion_steps: int = 8, latent_slots: int = 16,
                      allowed_token_ids: list[int] | None = None,
                      temperature: float = 0.0, top_k: int = 0) -> torch.Tensor:
        """Generate a block through iterative masked-token refinement (discrete diffusion)."""
        if context_ids.ndim != 2 or context_ids.shape[1] < 1:
            raise ValueError("context_ids must be a non-empty [batch, sequence] tensor")
        if block_size < 1 or diffusion_steps < 1 or temperature < 0:
            raise ValueError("block_size and diffusion_steps must be positive; temperature cannot be negative")
        if context_ids.shape[1] + block_size > self.cfg.max_sequence_length:
            raise ValueError("context plus diffusion block exceeds configured maximum length")
        mask_id = self.cfg.special_id(MASK)
        allowed = allowed_token_ids or (
            list(range(self.cfg.text_vocab_size))
            + [self.cfg.special_id(EOS), self.cfg.special_id(TOOL_END)]
        )
        if not allowed or mask_id in allowed:
            raise ValueError("allowed token IDs must be non-empty and exclude the mask token")
        if any(token < 0 or token >= self.cfg.vocab_size for token in allowed):
            raise ValueError("allowed token ID lies outside the shared vocabulary")

        self.eval()
        block = torch.full(
            (context_ids.shape[0], block_size), mask_id,
            dtype=context_ids.dtype, device=context_ids.device,
        )
        for step in range(diffusion_steps):
            masked = block.eq(mask_id)
            if not bool(masked.any()):
                break
            complete_input = torch.cat([context_ids, block], dim=1)
            logits = self.forward_tldm(complete_input, latent_slots=latent_slots)[:, -block_size:, :].float()
            allowed_mask = torch.ones(logits.shape[-1], dtype=torch.bool, device=logits.device)
            allowed_mask[allowed] = False
            logits = logits.masked_fill(allowed_mask.view(1, 1, -1), float("-inf"))
            if temperature > 0:
                logits = logits / temperature
            if top_k > 0:
                k = min(top_k, len(allowed))
                threshold = torch.topk(logits, k, dim=-1).values[..., -1:]
                logits = logits.masked_fill(logits < threshold, float("-inf"))
            probabilities = torch.softmax(logits, dim=-1)
            predictions = probabilities.argmax(dim=-1) if temperature == 0 else torch.multinomial(
                probabilities.reshape(-1, probabilities.shape[-1]), 1
            ).reshape(block.shape)
            confidence = probabilities.max(dim=-1).values

            # Reveal the most confident positions first; the final pass fills
            # every remaining mask, exactly as a bounded discrete denoiser.
            for batch_index in range(block.shape[0]):
                positions_to_fill = masked[batch_index].nonzero(as_tuple=False).flatten()
                remaining_passes = diffusion_steps - step
                reveal_count = max(1, math.ceil(positions_to_fill.numel() / remaining_passes))
                ranked = torch.topk(
                    confidence[batch_index, positions_to_fill],
                    min(reveal_count, positions_to_fill.numel()),
                ).indices
                selected = positions_to_fill[ranked]
                block[batch_index, selected] = predictions[batch_index, selected]
        if bool(block.eq(mask_id).any()):
            raise RuntimeError("T-LDM diffusion writer left masked tokens unrevealed")
        return block

    def forward(self, ids: torch.Tensor, causal: bool = True) -> torch.Tensor:
        return self.lm_head(self.forward_hidden(ids, causal=causal))

    def encode_image(self, images: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        images = images.float()
        patches = patchify(images, self.cfg.patch_size)
        features = self.image_encoder(patches)
        ids, quantized, qloss = self.vision_quantizer(features)
        return ids, quantized, qloss

    def decode_image_latents(self, latents: torch.Tensor, height: int | None = None,
                             width: int | None = None) -> torch.Tensor:
        h = height or self.cfg.image_size
        w = width or self.cfg.image_size
        patches = torch.sigmoid(self.image_decoder(latents))
        return unpatchify(patches, h, w, self.cfg.patch_size)

    def decode_image_codes(self, ids: torch.Tensor, height: int | None = None,
                           width: int | None = None) -> torch.Tensor:
        return self.decode_image_latents(self.token_embedding(ids), height, width)

    def encode_audio(self, log_mel: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        if log_mel.ndim != 3 or log_mel.shape[-1] != self.cfg.audio_bins:
            raise ValueError("log_mel must have shape [batch, frames, audio_bins]")
        group = self.cfg.audio_group_frames
        pad = (-log_mel.shape[1]) % group
        if pad:
            log_mel = F.pad(log_mel, (0, 0, 0, pad))
        chunks = log_mel.reshape(log_mel.shape[0], -1, self.cfg.audio_token_dim)
        features = self.audio_encoder(chunks)
        ids, quantized, qloss = self.audio_quantizer(features)
        return ids, quantized, qloss

    def decode_audio_latents(self, latents: torch.Tensor) -> torch.Tensor:
        return self.audio_decoder(latents)

    def decode_audio_codes(self, ids: torch.Tensor) -> torch.Tensor:
        return self.decode_audio_latents(self.token_embedding(ids))

    def encode_motion(self, frame_differences: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        patches = patchify(frame_differences, self.cfg.patch_size)
        features = self.motion_encoder(patches)
        return self.motion_quantizer(features)

    def decode_motion_latents(self, latents: torch.Tensor, height: int | None = None,
                              width: int | None = None) -> torch.Tensor:
        h = height or self.cfg.image_size
        w = width or self.cfg.image_size
        patches = self.motion_decoder(latents)
        return unpatchify(torch.tanh(patches), h, w, self.cfg.patch_size)

    def decode_motion_codes(self, ids: torch.Tensor, height: int | None = None,
                            width: int | None = None) -> torch.Tensor:
        return self.decode_motion_latents(self.token_embedding(ids), height, width)

    @torch.no_grad()
    def generate(self, prompt_ids: torch.Tensor, max_new_tokens: int = 64,
                 allowed_range: tuple[int, int] | None = None,
                 allowed_token_ids: list[int] | None = None,
                 stop_token_ids: list[int] | None = None,
                 temperature: float = 0.8, top_k: int = 40) -> torch.Tensor:
        if prompt_ids.ndim != 2 or prompt_ids.shape[1] == 0:
            raise ValueError("prompt_ids must be a non-empty [batch, sequence] tensor")
        if temperature <= 0 or max_new_tokens < 0:
            raise ValueError("temperature must be positive and max_new_tokens non-negative")
        if allowed_range is not None and allowed_token_ids is not None:
            raise ValueError("choose allowed_range or allowed_token_ids, not both")
        if allowed_range is not None:
            start, end = allowed_range
            if not 0 <= start < end <= self.cfg.vocab_size:
                raise ValueError("invalid allowed token range")
        if allowed_token_ids is not None:
            if not allowed_token_ids or any(i < 0 or i >= self.cfg.vocab_size for i in allowed_token_ids):
                raise ValueError("allowed_token_ids must contain valid token IDs")
        stop_ids = set(stop_token_ids or [])
        if any(i < 0 or i >= self.cfg.vocab_size for i in stop_ids):
            raise ValueError("stop token outside model vocabulary")
        if allowed_range is not None and any(not allowed_range[0] <= i < allowed_range[1] for i in stop_ids):
            raise ValueError("stop tokens must be included in the allowed token set")
        if allowed_token_ids is not None and not stop_ids.issubset(set(allowed_token_ids)):
            raise ValueError("stop tokens must be included in allowed_token_ids")
        self.eval()
        output = prompt_ids
        stopped = torch.zeros(prompt_ids.shape[0], dtype=torch.bool, device=prompt_ids.device)
        for _ in range(max_new_tokens):
            context = output[:, -self.cfg.max_sequence_length:]
            logits = self(context, causal=True)[:, -1, :] / temperature
            if allowed_range is not None:
                mask = torch.ones_like(logits, dtype=torch.bool)
                mask[:, allowed_range[0]:allowed_range[1]] = False
                logits = logits.masked_fill(mask, float("-inf"))
            if allowed_token_ids is not None:
                mask = torch.ones_like(logits, dtype=torch.bool)
                mask[:, allowed_token_ids] = False
                logits = logits.masked_fill(mask, float("-inf"))
            if top_k > 0:
                finite_counts = torch.isfinite(logits).sum(dim=-1)
                k = min(top_k, int(finite_counts.min().item()))
                if k > 0:
                    threshold = torch.topk(logits, k, dim=-1).values[:, -1, None]
                    logits = logits.masked_fill(logits < threshold, float("-inf"))
            next_id = torch.multinomial(torch.softmax(logits, dim=-1), num_samples=1)
            next_id = torch.where(stopped[:, None], torch.full_like(next_id, self.cfg.special_id(PAD)), next_id)
            output = torch.cat([output, next_id], dim=1)
            if stop_ids:
                just_stopped = torch.zeros_like(stopped)
                for token_id in stop_ids:
                    just_stopped |= next_id.squeeze(1).eq(token_id)
                stopped |= just_stopped
                if bool(stopped.all()):
                    break
        return output

    @torch.no_grad()
    def generate_text(self, prompt_ids: torch.Tensor, max_new_tokens: int = 128,
                      temperature: float = 0.8, top_k: int = 40) -> torch.Tensor:
        """Generate text-only tokens through the unified core."""
        allowed = list(range(self.cfg.text_vocab_size)) + [self.cfg.special_id(EOS)]
        return self.generate(
            prompt_ids, max_new_tokens=max_new_tokens, allowed_token_ids=allowed,
            stop_token_ids=[self.cfg.special_id(EOS)], temperature=temperature, top_k=top_k,
        )

    @torch.no_grad()
    def generate_tool_payload(self, prompt_ids: torch.Tensor, max_new_tokens: int = 96,
                              temperature: float = 0.5, top_k: int = 20) -> torch.Tensor:
        """Generate a bounded JSON tool payload and stop at the trained tool terminator."""
        allowed = list(range(self.cfg.text_vocab_size)) + [
            self.cfg.special_id(TOOL_END), self.cfg.special_id(EOS),
        ]
        return self.generate(
            prompt_ids, max_new_tokens=max_new_tokens,
            allowed_token_ids=allowed,
            stop_token_ids=[self.cfg.special_id(TOOL_END), self.cfg.special_id(EOS)],
            temperature=temperature, top_k=top_k,
        )

    @torch.no_grad()
    def forward_hidden_adaptive(self, ids: torch.Tensor, min_cycles: int = 1,
                                max_cycles: int | None = None,
                                tolerance: float = 0.015) -> tuple[torch.Tensor, int]:
        """Inference-time recurrent compute, stopping when next-token distributions stabilize.

        Training uses the configured fixed cycle count. This parameter-free
        rule is an adaptive-compute heuristic, not a learned halting guarantee.
        """
        if ids.ndim != 2 or ids.shape[1] > self.cfg.max_sequence_length:
            raise ValueError("invalid token tensor for adaptive inference")
        max_cycles = max_cycles or self.cfg.recurrent_cycles
        if not 1 <= min_cycles <= max_cycles <= self.cfg.recurrent_cycles:
            raise ValueError("adaptive cycles must be within configured recurrent depth")
        positions = torch.arange(ids.shape[1], device=ids.device).unsqueeze(0)
        x = self.token_embedding(ids) + self.position_embedding(positions)
        x = x + self.modality_embedding(self._modality_ids(ids))
        previous_logits = None
        used_cycles = max_cycles
        for cycle in range(max_cycles):
            x = x + self.cycle_embedding.weight[cycle].view(1, 1, -1)
            for block in self.blocks:
                x = block(x, causal=True)
            current_logits = self.lm_head(self.final_norm(x)[:, -1, :]).float()
            if cycle + 1 >= min_cycles and previous_logits is not None:
                delta = (torch.softmax(current_logits, -1) - torch.softmax(previous_logits, -1)).abs().mean()
                if float(delta) <= tolerance:
                    used_cycles = cycle + 1
                    break
            previous_logits = current_logits
        return self.final_norm(x), used_cycles

    @torch.no_grad()
    def generate_image(self, max_new_tokens: int | None = None, temperature: float = 0.8, top_k: int = 40, *, prompt_ids: torch.Tensor | None = None, height: int | None = None, width: int | None = None) -> tuple[torch.Tensor, torch.Tensor]:
        if height is not None or width is not None:
            h = self.cfg.image_size if height is None else height
            w = self.cfg.image_size if width is None else width
            p = self.cfg.patch_size
            if (
                isinstance(h, bool) or isinstance(w, bool)
                or not isinstance(h, int) or not isinstance(w, int)
                or h < p or w < p or h % p or w % p
            ):
                raise ValueError(f"image dimensions must be positive multiples of patch_size={p}")
            patch_count = (h // p) * (w // p)
            if patch_count > self.cfg.max_sequence_length - 2:
                raise ValueError("generated image exceeds the shared-context patch budget")
        else:
            h = self.cfg.image_size
            w = self.cfg.image_size
            patch_count = self.cfg.image_tokens_per_frame

        if prompt_ids is None:
            prompt = torch.tensor([[self.cfg.special_id(BOS), self.cfg.special_id(IMAGE_START)]])
        else:
            prompt = prompt_ids.to(device=self.token_embedding.weight.device, dtype=torch.long)
            if prompt.ndim == 1:
                prompt = prompt.unsqueeze(0)
            image_start_id = self.cfg.special_id(IMAGE_START)
            if prompt.shape[1] == 0 or not torch.all(prompt[:, -1] == image_start_id):
                prompt = torch.cat((prompt, prompt.new_full((prompt.shape[0], 1), image_start_id)), dim=1)
            max_prompt = self.cfg.max_sequence_length - 1
            if max_prompt > 0 and prompt.shape[1] > max_prompt:
                prompt = prompt[:, -max_prompt:]

        count = patch_count if max_new_tokens is None else max_new_tokens
        generated = self.generate(
            prompt, max_new_tokens=count,
            allowed_range=(self.cfg.vision_start, self.cfg.audio_start),
            temperature=temperature, top_k=top_k,
        )
        codes = generated[:, prompt.shape[1]:]
        return codes, self.decode_image_codes(codes, height=h, width=w)

    @torch.no_grad()
    def generate_audio(self, code_count: int, temperature: float = 0.8,
                       top_k: int = 40) -> tuple[torch.Tensor, torch.Tensor]:
        if code_count <= 0:
            raise ValueError("audio code_count must be positive")
        prompt = torch.tensor([[self.cfg.special_id(BOS), self.cfg.special_id(AUDIO_START)]])
        generated = self.generate(
            prompt, max_new_tokens=code_count,
            allowed_range=(self.cfg.audio_start, self.cfg.motion_start),
            temperature=temperature, top_k=top_k,
        )
        codes = generated[:, prompt.shape[1]:]
        mel = self.decode_audio_codes(codes).reshape(
            codes.shape[0], -1, self.cfg.audio_bins
        )
        return codes, mel

    @torch.no_grad()
    def iter_generate_video(
        self, frame_count: int, temperature: float = 0.8, top_k: int = 40,
        *, prompt_ids: torch.Tensor | None = None,
        height: int | None = None, width: int | None = None,
    ):
        """Yield autoregressive frames using rolling shared-token temporal context.

        Four frames is the training sample window, not an inference duration limit.
        This method uses the same shared image/motion codebooks and Transformer as
        the joint trainer; no auxiliary video model or parameters are introduced.
        """
        if isinstance(frame_count, bool) or not isinstance(frame_count, int) or not 1 <= frame_count <= 1200:
            raise ValueError("frame_count must be an integer from 1 to 1200")
        height = self.cfg.image_size if height is None else height
        width = self.cfg.image_size if width is None else width
        patch = self.cfg.patch_size
        if (
            isinstance(height, bool) or isinstance(width, bool)
            or not isinstance(height, int) or not isinstance(width, int)
            or height < patch or width < patch or height % patch or width % patch
        ):
            raise ValueError(f"video dimensions must be positive multiples of patch_size={patch}")
        patch_count = (height // patch) * (width // patch)
        if patch_count > self.cfg.max_sequence_length - 2:
            raise ValueError("each generated video frame exceeds the shared-context patch budget")

        if prompt_ids is None:
            stream = torch.tensor([[
                self.cfg.special_id(BOS), self.cfg.special_id(VIDEO_START),
                self.cfg.special_id(VIDEO_FRAME),
            ]], dtype=torch.long, device=self.token_embedding.weight.device)
        else:
            if (
                not isinstance(prompt_ids, torch.Tensor) or prompt_ids.ndim != 2
                or prompt_ids.shape[0] < 1 or prompt_ids.shape[1] < 1
                or prompt_ids.dtype not in (torch.int32, torch.int64)
            ):
                raise ValueError("prompt_ids must be a non-empty integer [batch, sequence] tensor")
            if prompt_ids.min().item() < 0 or prompt_ids.max().item() >= self.cfg.vocab_size:
                raise ValueError("video prompt contains a token outside the shared vocabulary")
            stream = prompt_ids.to(device=self.token_embedding.weight.device, dtype=torch.long)
            if stream[0, -1].item() != self.cfg.special_id(VIDEO_FRAME):
                raise ValueError("conditioned video prompt must end with VIDEO_FRAME")

        for frame_index in range(frame_count):
            if frame_index > 0:
                motion_prefix = stream.new_full((stream.shape[0], 1), self.cfg.special_id(MOTION_START))
                motion_context = torch.cat((stream, motion_prefix), dim=1)
                motion_full = self.generate(
                    motion_context, max_new_tokens=patch_count,
                    allowed_range=(self.cfg.motion_start, self.cfg.special_start),
                    temperature=temperature, top_k=top_k,
                )
                stream = torch.cat((
                    motion_full[:, -self.cfg.max_sequence_length:],
                    motion_full.new_full((motion_full.shape[0], 1), self.cfg.special_id(VIDEO_FRAME)),
                ), dim=1)

            frame_full = self.generate(
                stream, max_new_tokens=patch_count,
                allowed_range=(self.cfg.vision_start, self.cfg.audio_start),
                temperature=temperature, top_k=top_k,
            )
            frame_codes = frame_full[:, stream.shape[1]:]
            if frame_codes.shape[1] != patch_count:
                raise RuntimeError("video frame generation returned an incomplete patch sequence")
            stream = frame_full[:, -self.cfg.max_sequence_length:]
            yield self.decode_image_codes(frame_codes, height=height, width=width)

        stream = torch.cat((
            stream,
            stream.new_full((stream.shape[0], 1), self.cfg.special_id(VIDEO_END)),
        ), dim=1)
        return stream

    @torch.no_grad()
    def generate_video(
        self, frame_count: int = 4, temperature: float = 0.8, top_k: int = 40,
        *, prompt_ids: torch.Tensor | None = None,
        height: int | None = None, width: int | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """Materialize a generated clip; use iter_generate_video for bounded-memory export."""
        iterator = self.iter_generate_video(
            frame_count, temperature, top_k, prompt_ids=prompt_ids,
            height=height, width=width,
        )
        frames = []
        while True:
            try:
                frames.append(next(iterator))
            except StopIteration as finished:
                stream = finished.value
                break
        frame_batch = torch.stack(frames, dim=1)
        # Preserve the historical [T,3,H,W] shape for one clip while keeping
        # batch and time dimensions distinct when multiple prompts are supplied.
        if frame_batch.shape[0] == 1:
            frame_batch = frame_batch.squeeze(0)
        return frame_batch, stream

    def adaptive_thought_steps(self, ids: torch.Tensor) -> torch.Tensor:
        """Predict a scalar continuation score per token; used by research evaluation only."""
        hidden = self.forward_hidden(ids, causal=True)
        return torch.sigmoid(self.halt_head(hidden)).squeeze(-1)

    def parameter_report(self) -> dict[str, int | float | str]:
        total = self.count_parameters()
        return {
            "parameters": total,
            "parameters_millions": round(total / 1_000_000, 3),
            "fp32_weight_bytes": total * 4,
            "fp16_weight_bytes": total * 2,
            "theoretical_4bit_weight_bytes": math.ceil(total / 2),
            "theoretical_1_58bit_weight_bytes": math.ceil(total * 1.58 / 8),
            "quantization_status": "full-precision training; low-bit packing is not yet enabled",
            "unique_blocks": self.cfg.unique_blocks,
            "recurrent_cycles": self.cfg.recurrent_cycles,
            "effective_block_applications": self.cfg.unique_blocks * self.cfg.recurrent_cycles,
            "native_tldm": "shared-embedding latent compressor + shared recurrent thinker + tied-vocabulary diffusion writer",
            "tldm_additional_trainable_parameters": 0,
            "tldm_latent_slots_default": 16,
            "tldm_thinker_block_applications": self.cfg.unique_blocks * self.cfg.recurrent_cycles,
            "tldm_writer_block_applications": self.cfg.unique_blocks * self.cfg.recurrent_cycles,
        }
