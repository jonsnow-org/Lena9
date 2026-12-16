"""Inference-only runtime for trusted OneCore V3 checkpoints.

The checkpoint must come from a trusted OneCore training artifact. Its SHA-256
is checked before deserialization. This runtime never executes generated tool
calls or treats model output as code.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import torch
from PIL import Image
from scipy.signal import resample_poly

from .vision import fit_images_to_patch_budget
from tokenizers import Tokenizer

from .config import V3Config
from .core import (AUDIO_END, AUDIO_START, BOS, EOS, IMAGE_END, IMAGE_START, MASK, MOTION_START, TEXT_START, TOOL_END, TOOL_START, VIDEO_END, VIDEO_FRAME, VIDEO_START, OneCoreV3)

_REQUIRED_SPECIAL_TOKENS = ("[UNK]", "[BOS]", "[EOS]", "[PAD]")
_HEX = frozenset("0123456789abcdef")


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _require_sha256(value: str, field: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in _HEX for character in value)
    ):
        raise ValueError(f"{field} must be a lowercase SHA-256 hex digest")
    return value


def _finite_state_tensor(name: str, tensor: torch.Tensor) -> None:
    if not isinstance(tensor, torch.Tensor):
        raise ValueError(f"V3 checkpoint model tensor is invalid: {name}")
    if tensor.is_floating_point() or tensor.is_complex():
        if not torch.isfinite(tensor).all().item():
            raise ValueError(f"V3 checkpoint contains non-finite model weights: {name}")


class OneCoreV3Inference:
    """Read-only multimodal inference facade over one verified V3 checkpoint."""

    def __init__(
        self,
        model: OneCoreV3,
        tokenizer: Tokenizer,
        config: V3Config,
        *,
        checkpoint_sha256: str,
        tokenizer_sha256: str,
        global_step: int,
        device: torch.device,
    ) -> None:
        self.model = model
        self.tokenizer = tokenizer
        self.config = config
        self.checkpoint_sha256 = _require_sha256(checkpoint_sha256, "checkpoint_sha256")
        self.tokenizer_sha256 = _require_sha256(tokenizer_sha256, "tokenizer_sha256")
        self.global_step = global_step
        self.device = device
        self.special_ids = {
            token: tokenizer.token_to_id(token)
            for token in _REQUIRED_SPECIAL_TOKENS
        }
        if any(value is None for value in self.special_ids.values()):
            raise ValueError("V3 inference tokenizer is missing a required special token")
        self.model.eval()
        for parameter in self.model.parameters():
            parameter.requires_grad_(False)

    @classmethod
    def from_checkpoint(
        cls,
        checkpoint_path: str | Path,
        *,
        expected_checkpoint_sha256: str,
        device: str | torch.device = "cpu",
        allow_untrained: bool = False,
        quantize_cpu: bool = False,
    ) -> "OneCoreV3Inference":
        """Load only a hash-pinned checkpoint from a trusted OneCore artifact.

        torch.load must deserialize the full training checkpoint format, which
        contains Python and NumPy RNG state in addition to tensors. Do not point
        this method at arbitrary or user-uploaded pickle files.
        """
        expected_sha = _require_sha256(
            expected_checkpoint_sha256, "expected_checkpoint_sha256"
        )
        path = Path(checkpoint_path).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"OneCore V3 checkpoint not found: {path}")
        actual_sha = sha256_file(path)
        if actual_sha != expected_sha:
            raise ValueError("OneCore V3 checkpoint SHA-256 does not match the trusted artifact digest")

        target_device = torch.device(device)
        if target_device.type == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("CUDA was requested for V3 inference but is not available")
        if target_device.type not in {"cpu", "cuda"}:
            raise ValueError("V3 inference supports CPU or CUDA devices only")

        payload = torch.load(path, map_location="cpu", weights_only=False)
        if not isinstance(payload, dict):
            raise ValueError("V3 checkpoint payload must be a mapping")
        version = payload.get("format_version")
        if isinstance(version, bool) or version != 1:
            raise ValueError("unsupported OneCore V3 checkpoint format")
        if payload.get("architecture_family") != "onecore-v3":
            raise ValueError("checkpoint is not a OneCore V3 artifact")

        config_value = payload.get("config")
        if not isinstance(config_value, dict):
            raise ValueError("OneCore V3 checkpoint is missing its architecture config")
        try:
            config = V3Config(**config_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"OneCore V3 checkpoint config is invalid: {exc}") from exc
        if config.to_dict() != config_value:
            raise ValueError("OneCore V3 checkpoint config is not in canonical form")
        if payload.get("config_sha256") != config.fingerprint:
            raise ValueError("OneCore V3 checkpoint configuration fingerprint mismatch")

        raw_step = payload.get("global_step")
        if isinstance(raw_step, bool) or not isinstance(raw_step, int) or raw_step < 0:
            raise ValueError("OneCore V3 checkpoint global_step is invalid")
        if raw_step < 1 and not allow_untrained:
            raise ValueError(
                "refusing inference from an untrained checkpoint; "
                "set allow_untrained=True only for architecture smoke tests"
            )

        tokenizer_json = payload.get("tokenizer_json")
        if not isinstance(tokenizer_json, bytes):
            raise ValueError("OneCore V3 checkpoint is missing its tokenizer JSON bytes")
        tokenizer_sha = hashlib.sha256(tokenizer_json).hexdigest()
        if tokenizer_sha != payload.get("tokenizer_sha256"):
            raise ValueError("OneCore V3 checkpoint tokenizer SHA-256 mismatch")
        try:
            tokenizer = Tokenizer.from_str(tokenizer_json.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"OneCore V3 checkpoint tokenizer JSON is invalid: {exc}") from exc
        actual_vocab = int(tokenizer.get_vocab_size(with_added_tokens=True))
        saved_vocab = payload.get("tokenizer_vocab_size")
        if (
            isinstance(saved_vocab, bool)
            or not isinstance(saved_vocab, int)
            or actual_vocab != saved_vocab
            or actual_vocab != config.text_vocab_size
        ):
            raise ValueError("OneCore V3 checkpoint tokenizer vocabulary does not match its config")
        if payload.get("tokenizer_file") is not None:
            raise ValueError("unexpected tokenizer path metadata in OneCore V3 checkpoint")
        for token in _REQUIRED_SPECIAL_TOKENS:
            if tokenizer.token_to_id(token) is None:
                raise ValueError(f"OneCore V3 inference tokenizer is missing {token}")

        model_state = payload.get("model_state_dict")
        if not isinstance(model_state, dict):
            raise ValueError("OneCore V3 checkpoint is missing model_state_dict")
        model = config.build_model()
        current_state = model.state_dict()
        if set(model_state) != set(current_state):
            missing = sorted(set(current_state) - set(model_state))
            extra = sorted(set(model_state) - set(current_state))
            raise ValueError(
                "OneCore V3 checkpoint model keys differ from the config "
                f"(missing={missing[:5]}, extra={extra[:5]})"
            )
        for name, current_tensor in current_state.items():
            saved_tensor = model_state[name]
            _finite_state_tensor(name, saved_tensor)
            if saved_tensor.shape != current_tensor.shape or saved_tensor.dtype != current_tensor.dtype:
                raise ValueError(f"OneCore V3 checkpoint tensor shape/dtype mismatch: {name}")
        model.load_state_dict(model_state, strict=True)
        model.to(target_device)
        model.eval()
        if quantize_cpu and target_device.type == "cpu":
            from onecore.v3.quantization import configure_cpu_runtime, quantize_v3_for_cpu

            configure_cpu_runtime()
            model = quantize_v3_for_cpu(model)
        return cls(
            model,
            tokenizer,
            config,
            checkpoint_sha256=actual_sha,
            tokenizer_sha256=tokenizer_sha,
            global_step=raw_step,
            device=target_device,
        )

    def _prompt_ids(self, prompt: str, *, append_eos: bool = False) -> list[int]:
        if not isinstance(prompt, str):
            raise TypeError("prompt must be a string")
        encoded = self.tokenizer.encode(prompt, add_special_tokens=False).ids
        values = [self.config.special_id(BOS), *encoded]
        if append_eos:
            values.append(self.config.special_id(EOS))
        return values

    def _condition_tensor(self, prompt: str | None) -> torch.Tensor | None:
        if prompt is None:
            return None
        ids = self._prompt_ids(prompt, append_eos=True)
        return torch.tensor([ids], dtype=torch.long, device=self.device)

    @torch.inference_mode()
    def generate_text(
        self,
        prompt: str,
        *,
        max_new_tokens: int = 128,
        temperature: float = 0.0,
        top_k: int = 50,
        seed: int | None = None,
        max_context_tokens: int = 512,
        repetition_penalty: float = 1.0,
        no_repeat_ngram_size: int = 0,
        stop_sequences: tuple[str, ...] | list[str] | None = None,
    ) -> str:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("text generation prompt must not be empty")
        if isinstance(max_new_tokens, bool) or not isinstance(max_new_tokens, int) or not 1 <= max_new_tokens <= 2048:
            raise ValueError("max_new_tokens must be an integer from 1 to 2048")
        if not math.isfinite(temperature) or temperature < 0 or temperature > 5:
            raise ValueError("temperature must be finite and in [0, 5]")
        if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1:
            raise ValueError("top_k must be a positive integer")
        if (isinstance(max_context_tokens, bool) or not isinstance(max_context_tokens, int)
                or max_context_tokens < 2 or max_context_tokens > self.config.max_sequence_length):
            raise ValueError(f"max_context_tokens must be an integer from 2 to {self.config.max_sequence_length}")
        if isinstance(repetition_penalty, bool) or not isinstance(repetition_penalty, (int, float)) or not math.isfinite(repetition_penalty) or repetition_penalty < 1.0:
            raise ValueError("repetition_penalty must be finite and >= 1.0")
        if isinstance(no_repeat_ngram_size, bool) or not isinstance(no_repeat_ngram_size, int) or no_repeat_ngram_size < 0:
            raise ValueError("no_repeat_ngram_size must be a non-negative integer")
        normalized_stops: tuple[str, ...] = ()
        if stop_sequences is not None:
            if isinstance(stop_sequences, (str, bytes)) or not isinstance(stop_sequences, (tuple, list)):
                raise ValueError("stop_sequences must be a tuple or list of strings")
            if any(not isinstance(item, str) for item in stop_sequences):
                raise ValueError("stop_sequences entries must be strings")
            normalized_stops = tuple(item for item in stop_sequences if item)

        sequence = self._prompt_ids(prompt, append_eos=False)
        if len(sequence) > max_context_tokens:
            sequence = [sequence[0], *sequence[-(max_context_tokens - 1):]]
        generated: list[int] = []
        generator = None
        if seed is not None:
            generator = torch.Generator(device=self.device)
            generator.manual_seed(int(seed))
        eos_id = self.config.special_id(EOS)
        tokenizer_blocked = {
            int(self.special_ids["[UNK]"]), int(self.special_ids["[BOS]"]),
            int(self.special_ids["[EOS]"]), int(self.special_ids["[PAD]"]),
        }
        allowed = torch.zeros(self.config.vocab_size, dtype=torch.bool, device=self.device)
        allowed[:self.config.text_vocab_size] = True
        allowed[eos_id] = True

        for _ in range(max_new_tokens):
            input_ids = torch.tensor([sequence], dtype=torch.long, device=self.device)
            logits = self.model.forward_text(input_ids)[0, -1].float().clone()
            logits.masked_fill_(~allowed, -torch.inf)
            for token_id in tokenizer_blocked:
                logits[token_id] = -torch.inf
            if repetition_penalty > 1.0:
                for token_id in set(sequence):
                    score = logits[token_id]
                    logits[token_id] = score / repetition_penalty if score > 0 else score * repetition_penalty
            if no_repeat_ngram_size >= 2 and len(sequence) >= no_repeat_ngram_size - 1:
                prefix = tuple(sequence[-(no_repeat_ngram_size - 1):])
                for i in range(len(sequence) - no_repeat_ngram_size + 1):
                    if tuple(sequence[i : i + no_repeat_ngram_size - 1]) == prefix:
                        logits[sequence[i + no_repeat_ngram_size - 1]] = -torch.inf
            if temperature == 0:
                next_id = int(torch.argmax(logits).item())
            else:
                logits = logits / temperature
                if top_k < logits.numel():
                    top_values, _ = torch.topk(logits, top_k)
                    logits[logits < top_values[-1]] = -torch.inf
                probabilities = torch.softmax(logits, dim=-1)
                next_id = int(torch.multinomial(probabilities, 1, generator=generator).item())
            generated.append(next_id)
            if next_id == eos_id:
                break
            if normalized_stops:
                partial_decoded = [token for token in generated if token < self.config.text_vocab_size and token not in tokenizer_blocked]
                partial_text = self.tokenizer.decode(partial_decoded, skip_special_tokens=True)
                if any(stop in partial_text for stop in normalized_stops):
                    break
            sequence.append(next_id)
            if len(sequence) > max_context_tokens:
                sequence = [sequence[0], *sequence[-(max_context_tokens - 1):]]
        decoded = [token for token in generated if token < self.config.text_vocab_size and token not in tokenizer_blocked]
        text = self.tokenizer.decode(decoded, skip_special_tokens=True)
        if normalized_stops:
            earliest_idx: int | None = None
            for stop in normalized_stops:
                idx = text.find(stop)
                if idx != -1 and (earliest_idx is None or idx < earliest_idx):
                    earliest_idx = idx
            if earliest_idx is not None:
                text = text[:earliest_idx]
        return text
    @torch.inference_mode()
    def generate_with_tools(self, prompt: str, *, max_new_tokens: int = 128, temperature: float = 0.0, top_k: int = 50, seed: int | None = None, max_context_tokens: int = 512, repetition_penalty: float = 1.0, no_repeat_ngram_size: int = 0, max_tool_turns: int = 3, stop_sequences: tuple[str, ...] | list[str] | None = None) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip(): raise ValueError("text generation prompt must not be empty")
        if isinstance(max_tool_turns, bool) or not isinstance(max_tool_turns, int) or max_tool_turns < 0: raise ValueError("max_tool_turns must be a non-negative integer")
        from onecore.v3.tool_runtime import execute_tool_call, parse_tool_call
        context = prompt.strip()
        tool_trace: list[dict[str, Any]] = []
        reply = ""
        for turn in range(max_tool_turns + 1):
            reply = self.generate_text(context, max_new_tokens=max_new_tokens, temperature=temperature, top_k=top_k, seed=seed, max_context_tokens=max_context_tokens, repetition_penalty=repetition_penalty, no_repeat_ngram_size=no_repeat_ngram_size, stop_sequences=stop_sequences)
            if turn >= max_tool_turns: break
            try: parsed_call = parse_tool_call(reply)
            except (ValueError, json.JSONDecodeError): break
            execution = execute_tool_call(parsed_call)
            tool_trace.append({"turn": turn + 1, "call": parsed_call, "execution": execution})
            observation = json.dumps(execution, ensure_ascii=False)
            context = chr(10).join([context, reply, f"Observation: {observation}", "Assistant:"])
        return {"text": reply, "tool_trace": tool_trace}

    @torch.inference_mode()
    def chat_reply(self, prompt: str, *, auto_tools: bool = True, max_new_tokens: int = 128) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("chat prompt must not be empty")
        stripped = prompt.strip()
        if (stripped.startswith("User:") and "\nAssistant:" in stripped) or stripped.endswith("Assistant:"):
            formatted_prompt = stripped
        else:
            formatted_prompt = f"User: {stripped}\nAssistant:"
        context_limit = min(512, int(self.config.max_sequence_length))
        balanced_kwargs: dict[str, Any] = {
            "max_context_tokens": context_limit,
            "max_new_tokens": max_new_tokens,
            "temperature": 0.25,
            "top_k": 40,
            "repetition_penalty": 1.2,
            "no_repeat_ngram_size": 3,
            "stop_sequences": ("\nUser:", "\nالمستخدم:"),
        }
        if auto_tools:
            return self.generate_with_tools(formatted_prompt, **balanced_kwargs)
        text = self.generate_text(formatted_prompt, **balanced_kwargs)
        return {"text": text, "tool_trace": []}

    def _image_input_tensor(self, image: torch.Tensor | np.ndarray) -> torch.Tensor:
        pixels = torch.as_tensor(image)
        if pixels.ndim == 3:
            if pixels.shape[0] in (3, 4):
                pixels = pixels.unsqueeze(0)
            elif pixels.shape[-1] in (3, 4):
                pixels = pixels.permute(2, 0, 1).unsqueeze(0)
        if pixels.ndim != 4 or pixels.shape[0] != 1:
            raise ValueError("image input must describe one RGB image in CHW or HWC form")
        if pixels.shape[1] == 4:
            pixels = pixels[:, :3]
        if pixels.shape[1] != 3 or min(pixels.shape[-2:]) < self.config.patch_size:
            raise ValueError("image input must have three channels and be at least one patch wide/high")
        pixels = pixels.to(device=self.device, dtype=torch.float32)
        if not torch.isfinite(pixels).all():
            raise ValueError("image input contains non-finite pixels")
        if pixels.max().item() > 1.0:
            if pixels.min().item() < 0.0 or pixels.max().item() > 255.0:
                raise ValueError("image pixel values must be in [0,1] or [0,255]")
            pixels = pixels / 255.0
        if pixels.min().item() < 0.0:
            raise ValueError("image pixel values cannot be negative")
        return pixels.clamp(0.0, 1.0)

    @torch.inference_mode()
    def generate_image(self, prompt: str | None = None, *, height: int | None = None,
                       width: int | None = None, temperature: float = 0.8,
                       top_k: int = 40) -> torch.Tensor:
        """Generate a variable-resolution image, optionally conditioned on text."""
        height = self.config.image_size if height is None else height
        width = self.config.image_size if width is None else width
        patch = self.config.patch_size
        if (
            isinstance(height, bool) or isinstance(width, bool)
            or not isinstance(height, int) or not isinstance(width, int)
            or height < patch or width < patch or height % patch or width % patch
        ):
            raise ValueError(f"image dimensions must be positive multiples of patch_size={patch}")
        patch_count = (height // patch) * (width // patch)
        if patch_count > self.config.max_sequence_length - 2:
            raise ValueError("requested image exceeds the shared-context patch budget")
        prefix = [self.config.special_id(BOS)]
        if prompt and prompt.strip():
            prompt_ids = self.tokenizer.encode(prompt, add_special_tokens=False).ids
            available = self.config.max_sequence_length - patch_count - 3
            if available < 1:
                raise ValueError("requested image leaves no context budget for its text prompt")
            prefix.append(self.config.special_id(TEXT_START))
            prefix.extend(prompt_ids[-available:])
        prefix.append(self.config.special_id(IMAGE_START))
        context = torch.tensor([prefix], dtype=torch.long, device=self.device)
        generated = self.model.generate(
            context, max_new_tokens=patch_count,
            allowed_range=(self.config.vision_start, self.config.audio_start),
            temperature=max(float(temperature), 0.01), top_k=top_k,
        )
        codes = generated[:, context.shape[1]:]
        return self.model.decode_image_codes(codes, height=height, width=width)

    @torch.inference_mode()
    def describe_image(self, image: torch.Tensor | np.ndarray, *,
                       max_new_tokens: int = 64) -> str:
        """Perceive an image and generate a text description using the shared core."""
        if (
            isinstance(max_new_tokens, bool) or not isinstance(max_new_tokens, int)
            or not 1 <= max_new_tokens <= min(256, self.config.max_sequence_length - 5)
        ):
            raise ValueError("max_new_tokens must fit the shared context and be from 1 to 256")
        pixels = self._image_input_tensor(image)
        patch_budget = self.config.max_sequence_length - 4 - max_new_tokens
        pixels = fit_images_to_patch_budget(pixels, self.config.patch_size, patch_budget)
        codes, _latents, _commitment = self.model.encode_image(pixels)
        prefix = torch.cat((
            torch.tensor([[self.config.special_id(BOS), self.config.special_id(IMAGE_START)]],
                         dtype=torch.long, device=self.device),
            codes.reshape(1, -1),
            torch.tensor([[self.config.special_id(IMAGE_END), self.config.special_id(TEXT_START)]],
                         dtype=torch.long, device=self.device),
        ), dim=1)
        generated = self.model.generate(
            prefix, max_new_tokens=max_new_tokens,
            allowed_token_ids=list(range(self.config.text_vocab_size)) + [self.config.special_id(EOS)],
            stop_token_ids=[self.config.special_id(EOS)],
            temperature=0.05, top_k=1,
        )
        text_ids = generated[0, prefix.shape[1]:].tolist()
        return self.tokenizer.decode(
            [token for token in text_ids if token < self.config.text_vocab_size],
            skip_special_tokens=True,
        )

    @staticmethod
    def _griffin_lim24(log_mel: torch.Tensor, samples: int, sample_rate: int = 24_000, mel_bins: int = 80) -> torch.Tensor:
        """Invert the model's 80-bin log-power mel representation with 24 Griffin-Lim iterations."""
        if log_mel.ndim != 3 or log_mel.shape[-1] != mel_bins or samples < 1:
            raise ValueError(f"audio synthesis requires [batch, mel_frames, {mel_bins}] and positive samples")
        n_fft, hop = 400, 160
        device, dtype = log_mel.device, log_mel.dtype
        frequencies = torch.linspace(0, sample_rate / 2, n_fft // 2 + 1, device=device, dtype=dtype)
        mel_max = 2595.0 * torch.log10(torch.tensor(1.0 + (sample_rate / 2) / 700.0, device=device, dtype=dtype))
        mel_points = torch.linspace(0.0, float(mel_max), mel_bins + 2, device=device, dtype=dtype)
        hz_points = 700.0 * (torch.pow(10.0, mel_points / 2595.0) - 1.0)
        filters = []
        for index in range(mel_bins):
            left, center, right = hz_points[index:index + 3]
            rising = (frequencies - left) / (center - left).clamp_min(1e-6)
            falling = (right - frequencies) / (right - center).clamp_min(1e-6)
            filters.append(torch.minimum(rising, falling).clamp(0.0, 1.0))
        bank = torch.stack(filters, dim=0)
        mel_power = torch.exp(log_mel.transpose(1, 2).clamp(-20.0, 20.0))
        linear_power = torch.einsum("fm,bmt->bft", torch.linalg.pinv(bank), mel_power).clamp_min(1e-8)
        magnitude = linear_power.sqrt()
        target_frames = samples // hop + 1
        magnitude = magnitude[..., :target_frames]
        if magnitude.shape[-1] < target_frames:
            magnitude = torch.nn.functional.pad(magnitude, (0, target_frames - magnitude.shape[-1]))
        generator = torch.Generator(device=device).manual_seed(20261124)
        phase = (torch.rand(magnitude.shape, generator=generator, device=device, dtype=dtype) * 2.0 - 1.0) * math.pi
        window = torch.hann_window(n_fft, device=device, dtype=dtype)
        spectrum = torch.polar(magnitude, phase)
        for _ in range(24):
            waveform = torch.istft(spectrum, n_fft=n_fft, hop_length=hop, win_length=n_fft,
                                   window=window, center=True, length=samples)
            rebuilt = torch.stft(waveform, n_fft=n_fft, hop_length=hop, win_length=n_fft,
                                 window=window, center=True, pad_mode="constant",
                                 return_complex=True)
            rebuilt = rebuilt[..., :target_frames]
            if rebuilt.shape[-1] < target_frames:
                rebuilt = torch.nn.functional.pad(rebuilt, (0, target_frames - rebuilt.shape[-1]))
            phase = rebuilt / rebuilt.abs().clamp_min(1e-8)
            spectrum = magnitude * phase
        waveform = torch.istft(spectrum, n_fft=n_fft, hop_length=hop, win_length=n_fft,
                               window=window, center=True, length=samples)
        return waveform.unsqueeze(1)

    def _normalize_audio_input(self, waveform: torch.Tensor | np.ndarray, sample_rate: int) -> torch.Tensor:
        if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate < 1:
            raise ValueError("sample_rate must be a positive integer")
        samples = torch.as_tensor(waveform, dtype=torch.float32)
        if samples.ndim == 1:
            samples = samples.reshape(1, 1, -1)
        elif samples.ndim == 2:
            samples = samples.unsqueeze(1)  # [batch, samples], mono
        elif samples.ndim != 3:
            raise ValueError("audio must have shape [samples], [batch,samples], or [batch,channels,samples]")
        if samples.shape[0] != 1 or samples.shape[1] not in (1, 2) or samples.shape[-1] < 1:
            raise ValueError("inference accepts one non-empty mono or stereo recording")
        if not torch.isfinite(samples).all():
            raise ValueError("audio input contains non-finite samples")
        samples = samples.clamp(-1.0, 1.0)
        if sample_rate != self.config.audio_sample_rate:
            ratio_gcd = math.gcd(sample_rate, self.config.audio_sample_rate)
            up = self.config.audio_sample_rate // ratio_gcd
            down = sample_rate // ratio_gcd
            array = resample_poly(samples.detach().cpu().numpy(), up, down, axis=-1)
            samples = torch.from_numpy(np.asarray(array, dtype=np.float32))
        return samples.to(device=self.device, dtype=torch.float32)

    def _conditioned_text(self, prefix: torch.Tensor, *, max_new_tokens: int,
                          temperature: float = 0.0, top_k: int = 50) -> str:
        if prefix.shape[1] + max_new_tokens > self.config.max_sequence_length:
            max_new_tokens = self.config.max_sequence_length - prefix.shape[1]
        if max_new_tokens < 1:
            raise ValueError("conditioned input leaves no room for text decoding")
        generated = self.model.generate(
            prefix, max_new_tokens=max_new_tokens,
            allowed_token_ids=list(range(self.config.text_vocab_size)) + [self.config.special_id(EOS)],
            stop_token_ids=[self.config.special_id(EOS)],
            temperature=max(float(temperature), 0.01), top_k=top_k,
        )
        text_ids = generated[0, prefix.shape[1]:].tolist()
        return self.tokenizer.decode(
            [token for token in text_ids if token < self.config.text_vocab_size],
            skip_special_tokens=True,
        )

    @torch.inference_mode()
    def transcribe_audio(self, waveform: torch.Tensor | np.ndarray, *, sample_rate: int,
                         max_new_tokens: int = 128) -> str:
        """Hear mono/stereo audio and decode speech text in bounded 10-second windows."""
        if isinstance(max_new_tokens, bool) or not isinstance(max_new_tokens, int) or not 1 <= max_new_tokens <= 192:
            raise ValueError("max_new_tokens must be an integer from 1 to 192")
        audio = self._normalize_audio_input(waveform, sample_rate)
        chunk_samples = 10 * self.config.audio_sample_rate
        transcripts = []
        for start in range(0, audio.shape[-1], chunk_samples):
            chunk = audio[..., start:start + chunk_samples]
            mel = self.model._waveform_to_log_mel(chunk, self.config.audio_sample_rate)
            codes, _latents, _commitment = self.model.encode_audio(mel)
            prefix = torch.cat((
                torch.tensor([[self.config.special_id(BOS), self.config.special_id(AUDIO_START)]],
                             dtype=torch.long, device=self.device),
                codes.reshape(1, -1),
                torch.tensor([[self.config.special_id(AUDIO_END), self.config.special_id(TEXT_START)]],
                             dtype=torch.long, device=self.device),
            ), dim=1)
            text = self._conditioned_text(prefix, max_new_tokens=max_new_tokens)
            if text.strip():
                transcripts.append(text.strip())
        return " ".join(transcripts)

    @torch.inference_mode()
    def generate_audio(self, prompt: str | None = None, *, samples: int,
                       temperature: float = 0.8, top_k: int = 40) -> torch.Tensor:
        """Generate waveform audio, optionally conditioned on a text prompt."""
        if isinstance(samples, bool) or not isinstance(samples, int) or samples < 1:
            raise ValueError("samples must be a positive integer")
        mel_frames = samples // 160 + 1
        code_count = (mel_frames + self.config.audio_group_frames - 1) // self.config.audio_group_frames
        if code_count > self.config.max_sequence_length - 2:
            raise ValueError("requested audio duration exceeds the shared-context token budget")
        prefix = [self.config.special_id(BOS)]
        if prompt and prompt.strip():
            prompt_ids = self.tokenizer.encode(prompt, add_special_tokens=False).ids
            available = self.config.max_sequence_length - code_count - 3
            if available < 1:
                raise ValueError("requested audio duration leaves no context budget for text conditioning")
            prefix.append(self.config.special_id(TEXT_START))
            prefix.extend(prompt_ids[-available:])
        prefix.append(self.config.special_id(AUDIO_START))
        context = torch.tensor([prefix], dtype=torch.long, device=self.device)
        generated = self.model.generate(
            context, max_new_tokens=code_count,
            allowed_range=(self.config.audio_start, self.config.motion_start),
            temperature=max(float(temperature), 0.01), top_k=top_k,
        )
        codes = generated[:, context.shape[1]:]
        log_mel = self.model.decode_audio_codes(codes).reshape(
            codes.shape[0], -1, self.config.audio_bins
        )
        return self._griffin_lim24(
            log_mel, samples, self.config.audio_sample_rate, self.config.audio_bins
        )

    @torch.inference_mode()
    def generate_video_chunks(self, prompt: str | None = None, *, frames: int = 4,
                              height: int | None = None, width: int | None = None,
                              temperature: float = 0.8, top_k: int = 40,
                              chunk_frames: int | None = None):
        """Generate arbitrary-length video incrementally in small frame batches."""
        if isinstance(frames, bool) or not isinstance(frames, int) or not 1 <= frames <= 1200:
            raise ValueError("frames must be an integer from 1 to 1200")
        height = self.config.image_size if height is None else height
        width = self.config.image_size if width is None else width
        patch = self.config.patch_size
        if (
            isinstance(height, bool) or isinstance(width, bool)
            or not isinstance(height, int) or not isinstance(width, int)
            or height < patch or width < patch or height % patch or width % patch
        ):
            raise ValueError(f"video dimensions must be positive multiples of patch_size={patch}")
        chunk = self.config.video_generation_chunk_frames if chunk_frames is None else chunk_frames
        if isinstance(chunk, bool) or not isinstance(chunk, int) or chunk < 1:
            raise ValueError("chunk_frames must be a positive integer")
        prompt_ids = [self.config.special_id(BOS)]
        if prompt and prompt.strip():
            code_count = (height // patch) * (width // patch)
            prompt_ids.append(self.config.special_id(TEXT_START))
            encoded = self.tokenizer.encode(prompt, add_special_tokens=False).ids
            available = self.config.max_sequence_length - code_count - 4
            if available < 1:
                raise ValueError("frame resolution leaves no context budget for video text conditioning")
            prompt_ids.extend(encoded[-available:])
        prompt_ids.extend((self.config.special_id(VIDEO_START), self.config.special_id(VIDEO_FRAME)))
        context = torch.tensor([prompt_ids], dtype=torch.long, device=self.device)
        pending = []
        for frame in self.model.iter_generate_video(
            frames, temperature=max(float(temperature), 0.01), top_k=top_k,
            prompt_ids=context, height=height, width=width,
        ):
            pending.append(frame)
            if len(pending) >= chunk:
                yield torch.stack(pending, dim=1)
                pending.clear()
        if pending:
            yield torch.stack(pending, dim=1)

    @torch.inference_mode()
    def generate_video(self, prompt: str | None = None, *, frames: int = 4,
                       height: int | None = None, width: int | None = None,
                       temperature: float = 0.8, top_k: int = 40,
                       chunk_frames: int | None = None) -> torch.Tensor:
        chunks = list(self.generate_video_chunks(
            prompt, frames=frames, height=height, width=width,
            temperature=temperature, top_k=top_k, chunk_frames=chunk_frames,
        ))
        if not chunks:
            raise RuntimeError("video generation returned no frames")
        return torch.cat(chunks, dim=1)


def _save_image(path: Path, tensor: torch.Tensor) -> None:
    image = tensor[0].detach().float().cpu().clamp(0, 1)
    array = (image.permute(1, 2, 0).numpy() * 255.0).round().astype(np.uint8)
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(array, mode="RGB").save(path)


def _save_audio(path: Path, tensor: torch.Tensor, sample_rate: int) -> None:
    try:
        import soundfile as sf
    except ImportError as exc:
        raise RuntimeError("audio output requires the soundfile package") from exc
    audio = tensor[0].detach().float().cpu().clamp(-1, 1).transpose(0, 1).numpy()
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), audio, sample_rate, subtype="PCM_16")


def _save_video_chunks(path: Path, chunks, fps: float) -> None:
    """Mux generated frame chunks into a playable H.264 MP4 without holding the clip in RAM."""
    if path.suffix.lower() != ".mp4":
        raise ValueError("video output must use the .mp4 extension")
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError("fps must be finite and positive")
    try:
        import imageio.v2 as imageio
    except ImportError as exc:
        raise RuntimeError("MP4 output requires imageio and imageio-ffmpeg") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = imageio.get_writer(
        str(path), fps=fps, codec="libx264", quality=8, macro_block_size=1,
    )
    written = 0
    try:
        for chunk in chunks:
            if not isinstance(chunk, torch.Tensor) or chunk.ndim != 5 or chunk.shape[0] != 1:
                raise ValueError("video chunks must have shape [1, frames, 3, height, width]")
            video = chunk[0].detach().float().cpu().clamp(0, 1)
            if video.shape[1] != 3:
                raise ValueError("video chunks must contain RGB frames")
            for frame in video:
                array = (frame.permute(1, 2, 0).numpy() * 255.0).round().astype(np.uint8)
                writer.append_data(array)
                written += 1
    finally:
        writer.close()
    if written < 1:
        raise ValueError("cannot export an empty video")


def _save_video(path: Path, tensor: torch.Tensor, fps: float) -> None:
    try:
        import imageio.v3 as iio
    except ImportError as exc:
        raise RuntimeError("video output requires imageio and imageio-ffmpeg") from exc
    video = tensor[0].detach().float().cpu().clamp(0, 1)
    frames = (video.permute(0, 2, 3, 1).numpy() * 255.0).round().astype(np.uint8)
    path.parent.mkdir(parents=True, exist_ok=True)
    iio.imwrite(path, frames, fps=fps)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run inference from a trusted OneCore V3 checkpoint")
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--checkpoint-sha256", required=True)
    parser.add_argument("--device", default="cpu", choices=("cpu", "cuda"))
    parser.add_argument("--task", required=True, choices=("text", "image", "vision", "audio", "transcribe", "video"))
    parser.add_argument("--prompt", default="")
    parser.add_argument("--input", help="image/audio source path for vision or transcribe")
    parser.add_argument("--output")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--temperature", type=float, default=0.8)
    parser.add_argument("--top-k", type=int, default=40)
    parser.add_argument("--max-new-tokens", type=int, default=128)
    parser.add_argument("--height", type=int, default=64)
    parser.add_argument("--width", type=int, default=64)
    parser.add_argument("--duration-seconds", type=float, default=1.0)
    parser.add_argument("--frames", type=int, default=4)
    parser.add_argument("--fps", type=float, default=8.0)
    args = parser.parse_args(argv)

    runtime = OneCoreV3Inference.from_checkpoint(
        args.checkpoint,
        expected_checkpoint_sha256=args.checkpoint_sha256,
        device=args.device,
    )
    if args.task == "text":
        print(runtime.generate_text(
            args.prompt, max_new_tokens=args.max_new_tokens,
            temperature=args.temperature, top_k=args.top_k, seed=args.seed,
        ))
        return 0
    if args.task == "vision":
        if not args.input:
            parser.error("--input is required for the vision task")
        with Image.open(args.input) as image:
            pixels = np.asarray(image.convert("RGB"), dtype=np.uint8).copy()
        print(runtime.describe_image(pixels, max_new_tokens=min(args.max_new_tokens, 256)))
        return 0
    if args.task == "transcribe":
        if not args.input:
            parser.error("--input is required for the transcribe task")
        import soundfile as sf
        samples, rate = sf.read(args.input, dtype="float32", always_2d=True)
        waveform = torch.from_numpy(samples.T.copy()).unsqueeze(0)
        print(runtime.transcribe_audio(
            waveform, sample_rate=int(rate), max_new_tokens=min(args.max_new_tokens, 192),
        ))
        return 0
    if not args.output:
        parser.error("--output is required for image, audio and video tasks")
    output = Path(args.output)
    if args.task == "image":
        _save_image(output, runtime.generate_image(
            args.prompt or None, height=args.height, width=args.width,
            temperature=args.temperature, top_k=args.top_k,
        ))
    elif args.task == "audio":
        if not math.isfinite(args.duration_seconds) or args.duration_seconds <= 0:
            parser.error("--duration-seconds must be finite and positive")
        samples = round(args.duration_seconds * runtime.config.audio_sample_rate)
        _save_audio(output, runtime.generate_audio(
            args.prompt or None, samples=samples,
            temperature=args.temperature, top_k=args.top_k,
        ), runtime.config.audio_sample_rate)
    else:
        if not math.isfinite(args.fps) or args.fps <= 0:
            parser.error("--fps must be finite and positive")
        chunks = runtime.generate_video_chunks(
            args.prompt or None, frames=args.frames,
            height=args.height, width=args.width,
            temperature=args.temperature, top_k=args.top_k,
        )
        _save_video_chunks(output, chunks, args.fps)
    print(json.dumps({
        "task": args.task,
        "output": str(output.resolve()),
        "checkpoint_sha256": runtime.checkpoint_sha256,
        "global_step": runtime.global_step,
        "quality_certified": False,
    }, ensure_ascii=False))
    return 0




if __name__ == "__main__":
    raise SystemExit(main())
