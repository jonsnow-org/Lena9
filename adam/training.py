"""Provenance-checked five-family pretraining for Adam. Never auto-runs training."""
from __future__ import annotations

import hashlib
import json
import mmap
import os
import time
from array import array
import uuid
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import numpy as np
import torch
import torch.nn.functional as F

from adam import AdamModel, AdamTokenizer, SPECIAL_TOKENS, save_checkpoint, load_checkpoint, training_authorized, _unpatchify

FAMILIES = ("text", "tool", "image", "audio", "video")
SPLITS = ("train", "validation", "test")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

def _detect_adam_device(device=None):
    if device is not None:
        return torch.device(device), None
    if torch.cuda.is_available():
        return torch.device("cuda"), None
    if os.environ.get("USE_TPU", "1") != "0" and (
        os.environ.get("PJRT_DEVICE", "").upper() == "TPU"
        or os.environ.get("TPU_NAME")
        or os.environ.get("KAGGLE_TPU")
        or os.path.exists("/dev/accel0")
    ):
        try:
            import torch_xla.core.xla_model as xm  # type: ignore
            return xm.xla_device(), xm
        except Exception as exc:
            print(f"[ADAM][DEVICE] TPU present/requested but torch_xla unavailable ({exc}); using cpu", flush=True)
    return torch.device("cpu"), None


class AdamManifest:
    """Verify JSONL rows, ownership labels, row counts, and file digests for all splits."""
    def __init__(self, manifest_path: str | Path) -> None:
        self.path = Path(manifest_path).resolve(); self.root = self.path.parent
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if raw.get("name") != "Adam" or raw.get("schema_version") != 1:
            raise ValueError("manifest must identify Adam and schema_version=1")
        self.files: dict[str, dict[str, dict[str, Any]]] = {}
        for split in SPLITS:
            entries = raw.get("splits", {}).get(split)
            if not isinstance(entries, dict) or set(entries) != set(FAMILIES):
                raise ValueError(f"{split} manifest must contain exactly {FAMILIES}")
            self.files[split] = {}
            for family in FAMILIES:
                entry = entries[family]
                path = (self.root / entry["path"]).resolve()
                if self.root != path and self.root not in path.parents:
                    raise ValueError("manifest data path escapes the data root")
                if not path.is_file(): raise FileNotFoundError(path)
                digest = _sha256_file(path)
                if digest != entry.get("sha256"): raise ValueError(f"SHA-256 mismatch: {split}/{family}")
                declared_rows = int(entry.get("rows", 0)); actual_rows = 0
                with path.open("r", encoding="utf-8") as stream:
                    for line_no, line in enumerate(stream, 1):
                        if not line.strip():
                            raise ValueError(f"blank JSONL row at {split}/{family}:{line_no}")
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError(f"JSONL row must be an object at {split}/{family}:{line_no}")
                        if not row.get("id"): raise ValueError(f"missing stable row id at {split}/{family}:{line_no}")
                        if family in {"text", "tool"} and not (row.get("text") or row.get("content") or row.get("instruction") or row.get("prompt") or row.get("response") or row.get("output")):
                            raise ValueError(f"missing text payload at {split}/{family}:{line_no}")
                        if family in {"image", "audio", "video"}:
                            asset_sha = str(row.get("asset_sha256", ""))
                            if not row.get("asset") or len(asset_sha) != 64 or any(c not in "0123456789abcdef" for c in asset_sha):
                                raise ValueError(f"media row must include an asset and lowercase SHA-256 at {split}/{family}:{line_no}")
                        actual_rows += 1
                if declared_rows != actual_rows or actual_rows < 1:
                    raise ValueError(f"row count mismatch at {split}/{family}: declared={declared_rows}, actual={actual_rows}")
                self.files[split][family] = {"path": path, "sha256": digest, "rows": actual_rows}
        self.raw = raw; self.sha256 = _sha256_file(self.path)
        self.split_hashes = {s: hashlib.sha256("".join(self.files[s][f]["sha256"] for f in FAMILIES).encode()).hexdigest() for s in SPLITS}

    def readiness_report(self) -> dict[str, Any]:
        train_rows = {family: self.files["train"][family]["rows"] for family in FAMILIES}
        validation_rows = {family: self.files["validation"][family]["rows"] for family in FAMILIES}
        test_rows = {family: self.files["test"][family]["rows"] for family in FAMILIES}
        total = sum(train_rows.values())
        core_ready = total >= 30_000 and min(train_rows.values()) >= 100
        expert_ready = total >= 5_785_000 and min(validation_rows.values()) >= 10 and min(test_rows.values()) >= 10
        return {"train_rows": train_rows, "train_total": total,
                "validation_rows": validation_rows, "test_rows": test_rows,
                "core_stage_ready": core_ready, "expert_stage_data_volume_ready": expert_ready,
                "minimum_core_total": 30_000, "minimum_per_family": 100,
                "expert_target_total": 5_785_000}

    def summary(self) -> dict[str, Any]:
        return {"name": "Adam", "manifest_sha256": self.sha256, "split_hashes": self.split_hashes,
                "rows": {s: {f: self.files[s][f]["rows"] for f in FAMILIES} for s in SPLITS},
                "data_ownership": self.raw.get("data_ownership", "open"), "training_readiness": self.readiness_report()}


class _JsonlStream:
    """Memory-mapped JSONL stream with isolated cache and resumable deterministic cursor."""
    def __init__(self, path: Path, row_count: int, *, seed: int, shuffle: bool, cache_dir: Path) -> None:
        self.path, self.row_count, self.seed, self.shuffle = path, row_count, seed, shuffle
        self.file = path.open("rb")
        self.mapping = mmap.mmap(self.file.fileno(), 0, access=mmap.ACCESS_READ)
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_key = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]
        self.index_path = cache_dir / f"{cache_key}-{path.name}.offsets.npy"
        sidecar = self.index_path.with_suffix(self.index_path.suffix + ".sha256")
        file_digest = _sha256_file(path)
        if self.index_path.exists() and sidecar.exists() and sidecar.read_text().strip() == file_digest:
            self.offsets = np.load(self.index_path, mmap_mode="r")
        else:
            positions = array("Q")
            offset = 0
            size = len(self.mapping)
            while offset < size:
                positions.append(offset)
                nxt = self.mapping.find(b"\n", offset)
                if nxt < 0:
                    break
                offset = nxt + 1
            if len(positions) != row_count:
                raise ValueError(f"offset index mismatch for {path}: expected {row_count}, found {len(positions)}")
            temporary = self.index_path.with_suffix(self.index_path.suffix + ".tmp.npy")
            np.save(temporary, np.asarray(positions, dtype=np.int64))
            os.replace(temporary, self.index_path)
            sidecar.write_text(file_digest)
            self.offsets = np.load(self.index_path, mmap_mode="r")
        if len(self.offsets) != row_count:
            raise ValueError(f"bad cached offsets for {path}")
        self.epoch, self.position = 0, 0
        self.order = self._order()

    def _order(self) -> np.ndarray:
        if not self.shuffle:
            return np.arange(self.row_count, dtype=np.int64)
        return np.random.default_rng(self.seed + self.epoch).permutation(self.row_count)

    def next(self, count: int) -> list[dict[str, Any]]:
        if count < 1:
            raise ValueError("batch size must be positive")
        rows = []
        for _ in range(count):
            if self.position >= self.row_count:
                self.epoch += 1
                self.position = 0
                self.order = self._order()
            index = int(self.order[self.position])
            start = int(self.offsets[index])
            end = int(self.offsets[index + 1]) if index + 1 < self.row_count else len(self.mapping)
            raw = self.mapping[start:end].strip()
            self.position += 1
            row = json.loads(raw)
            if not isinstance(row, dict):
                raise ValueError(f"non-object JSONL record in {self.path}")
            rows.append(row)
        return rows

    def state_dict(self) -> dict[str, int]:
        return {"epoch": self.epoch, "position": self.position}

    def load_state_dict(self, state: Mapping[str, Any]) -> None:
        epoch, position = int(state["epoch"]), int(state["position"])
        if epoch < 0 or not 0 <= position <= self.row_count:
            raise ValueError("invalid data cursor")
        self.epoch, self.position = epoch, position
        self.order = self._order()

    def close(self) -> None:
        self.mapping.close()
        self.file.close()


class AdamMultiFamilyLoader:
    """One deterministic micro-batch per family in text/tool/image/audio/video order."""
    def __init__(self, manifest: AdamManifest, tokenizer: AdamTokenizer, cfg: Any,
                 *, split: str = "train", seed: int = 20261218, shuffle: Optional[bool] = None,
                 cache_dir: Optional[str | Path] = None) -> None:
        if split not in SPLITS:
            raise ValueError(f"split must be one of {SPLITS}")
        if tokenizer.manifest_sha256 != manifest.sha256:
            raise ValueError("tokenizer and dataset manifest provenance do not match")
        self.manifest, self.tokenizer, self.cfg, self.split = manifest, tokenizer, cfg, split
        should_shuffle = split == "train" if shuffle is None else bool(shuffle)
        index_dir = Path(cache_dir).resolve() if cache_dir is not None else manifest.root / ".adam_cache"
        self.streams = {f: _JsonlStream(manifest.files[split][f]["path"], manifest.files[split][f]["rows"],
                                        seed=seed + index * 1009, shuffle=should_shuffle, cache_dir=index_dir)
                        for index, f in enumerate(FAMILIES)}
        self.verified_assets: dict[str, str] = {}

    def _load_asset(self, row: Mapping[str, Any]) -> torch.Tensor:
        path = (self.manifest.root / row["asset"]).resolve()
        if self.manifest.root != path and self.manifest.root not in path.parents:
            raise ValueError("media asset path escapes data root")
        if not path.is_file(): raise FileNotFoundError(path)
        expected = str(row["asset_sha256"])
        cached_digest = self.verified_assets.get(str(path))
        if cached_digest is not None and cached_digest != expected:
            raise ValueError(f"one asset path is declared with conflicting hashes: {path}")
        if cached_digest is None:
            if _sha256_file(path) != expected:
                raise ValueError(f"media asset digest mismatch: {path}")
            self.verified_assets[str(path)] = expected
        payload = torch.load(path, map_location="cpu", weights_only=True)
        tensor = payload["tensor"] if isinstance(payload, dict) and "tensor" in payload else payload
        if not isinstance(tensor, torch.Tensor): raise TypeError(f"asset must contain a tensor: {path}")
        return tensor.float()

    def _resize_image(self, image: torch.Tensor) -> torch.Tensor:
        if image.ndim != 3 or image.shape[0] != 3:
            raise ValueError("image asset must be [3,H,W]")
        if not bool(torch.isfinite(image).all()) or image.min().item() < 0.0 or image.max().item() > 1.0:
            raise ValueError("image assets must be finite RGB tensors normalized to [0,1]")
        return F.interpolate(image.unsqueeze(0), size=(self.cfg.pano_h, self.cfg.pano_w), mode="bilinear", align_corners=False).squeeze(0)

    def _text_batch(self, family: str, rows: list[dict[str, Any]]) -> dict[str, torch.Tensor]:
        encoded = []
        for row in rows:
            text = row.get("text") or row.get("content")
            if not text:
                prompt = row.get("instruction") or row.get("prompt") or ""
                response = row.get("response") or row.get("output") or ""
                text = f"User: {prompt}\nAssistant: {response}"
            content_ids = [int(token_id) for token_id in self.tokenizer.encode(str(text))]
            if any(token_id < 0 or token_id >= self.cfg.text_vocab for token_id in content_ids):
                raise ValueError("tokenizer emitted an ID outside Adam's text vocabulary")
            # Preserve both boundary markers when a long row is truncated.
            content_ids = content_ids[: max(0, self.cfg.context_window - 2)]
            ids = [self.cfg.special_id(1)] + content_ids + [self.cfg.special_id(2)]
            if len(ids) < 2: raise ValueError(f"empty tokenized record in {family}")
            encoded.append(torch.tensor(ids, dtype=torch.long))
        max_len = max(x.numel() for x in encoded); pad = self.cfg.special_id(0)
        ids = torch.full((len(encoded), max_len), pad, dtype=torch.long)
        mask = torch.zeros((len(encoded), max_len), dtype=torch.bool)
        for i, row in enumerate(encoded): ids[i, :row.numel()] = row; mask[i, :row.numel()] = True
        return {"input_ids": ids, "attention_mask": mask}

    def next_joint_micro_batches(self, batch_size: int = 1) -> dict[str, dict[str, torch.Tensor]]:
        if batch_size < 1: raise ValueError("batch_size must be positive")
        result: dict[str, dict[str, torch.Tensor]] = {}
        for family in FAMILIES:
            rows = self.streams[family].next(batch_size)
            if len(rows) != batch_size: raise RuntimeError(f"unable to fill {family} micro-batch")
            if family in {"text", "tool"}:
                result[family] = self._text_batch(family, rows)
            elif family == "image":
                result[family] = {"images": torch.stack([self._resize_image(self._load_asset(r)) for r in rows])}
            elif family == "audio":
                tensors = [self._load_asset(r) for r in rows]
                if any(x.ndim != 2 or x.shape[-1] != self.cfg.audio_bins or not bool(torch.isfinite(x).all()) for x in tensors):
                    raise ValueError("audio assets must be finite [frames,audio_bins] log-mel tensors")
                if len({x.shape for x in tensors}) != 1: raise ValueError("audio rows in a micro-batch must use the same frame shape")
                result[family] = {"log_mel": torch.stack(tensors)}
            else:
                clips = []
                for row in rows:
                    clip = self._load_asset(row)
                    if clip.ndim != 4 or clip.shape[1] != 3 or not 1 <= clip.shape[0] <= self.cfg.max_video_frames:
                        raise ValueError("video asset must be [1..4,3,H,W]")
                    clips.append(torch.stack([self._resize_image(frame) for frame in clip]))
                if len({x.shape for x in clips}) != 1: raise ValueError("video rows in a micro-batch must have the same frame count")
                result[family] = {"frames": torch.stack(clips)}
        return result

    def state_dict(self) -> dict[str, Any]: return {f: stream.state_dict() for f, stream in self.streams.items()}
    def load_state_dict(self, state: Mapping[str, Any]) -> None:
        if set(state) != set(FAMILIES): raise ValueError("checkpoint data cursor families mismatch")
        for family, stream in self.streams.items(): stream.load_state_dict(state[family])
    def close(self) -> None:
        for stream in self.streams.values(): stream.close()


class AdamJointTrainer:
    """Accumulate the five family losses, then make exactly one optimizer update."""
    def __init__(self, model: AdamModel, manifest: AdamManifest, *, tokenizer: AdamTokenizer,
                 explicit_owner_approval: bool = False, learning_rate: float = 2e-4,
                 weight_decay: float = 0.1, max_grad_norm: float = 1.0,
                 device: Optional[str] = None) -> None:
        if not training_authorized(explicit_owner_approval):
            raise PermissionError("training is locked until the owner explicitly requests it")
        if tokenizer.manifest_sha256 != manifest.sha256:
            raise ValueError("tokenizer provenance does not match the training manifest")
        if tokenizer.sha256 is None or len(tokenizer.sha256) != 64:
            raise ValueError("verified tokenizer SHA-256 is required")
        readiness = manifest.readiness_report()
        if not readiness["core_stage_ready"]:
            raise RuntimeError(
                "training preflight blocked: Stage 1 requires at least 30,000 owner-owned TRAIN rows "
                "and at least 100 rows in each of the five families; "
                f"current total={readiness['train_total']}, per-family={readiness['train_rows']}"
            )
        self.model, self.manifest, self.tokenizer = model, manifest, tokenizer
        self.tokenizer_sha256, self.max_grad_norm = tokenizer.sha256, max_grad_norm
        self.run_id, self.session, self.parent_checkpoint_sha256 = uuid.uuid4().hex, 1, None
        self.device, self._xm = _detect_adam_device(device); self.model.to(self.device)
        print(f"[ADAM][DEVICE] device={self.device} xla={self._xm is not None}", flush=True)
        try:
            self.optimizer = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=learning_rate, betas=(0.9, 0.95),
                                                eps=1e-8, weight_decay=weight_decay,
                                                fused=(self.device.type == "cuda"))
        except (TypeError, RuntimeError):
            self.optimizer = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=learning_rate, betas=(0.9, 0.95),
                                                eps=1e-8, weight_decay=weight_decay)
        self.scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(self.optimizer, T_max=100000, eta_min=learning_rate * 0.1)
        use_fp16_scaler = self.device.type == "cuda" and not torch.cuda.is_bf16_supported()
        self.scaler = torch.amp.GradScaler("cuda", enabled=use_fp16_scaler); self.global_step = 0; self._last_jepa_loss: Optional[float] = None; self._last_tldm_loss: Optional[float] = None

    def _language_loss(self, batch: Mapping[str, Any], include_tldm: bool) -> torch.Tensor:
        ids = batch["input_ids"].to(self.device, dtype=torch.long)
        mask = batch["attention_mask"].to(self.device, dtype=torch.bool)
        if ids.ndim != 2 or ids.shape[1] < 2: raise ValueError("text/tool IDs must be [batch,sequence>=2]")
        logits = self.model(ids[:, :-1], causal=True, attention_mask=mask[:, :-1]); labels = ids[:, 1:].clone()
        labels[~mask[:, 1:]] = -100
        ce = F.cross_entropy(logits.reshape(-1, self.model.cfg.vocab), labels.reshape(-1), ignore_index=-100)
        tldm = self.model.tldm_masked_loss(ids, attention_mask=mask) if include_tldm else None; self._last_tldm_loss = float(tldm.detach().float().cpu()) if tldm is not None else None; return ce + (0.15 * tldm if tldm is not None else 0.0)

    def _shared_modal_token_loss(self, sequences: torch.Tensor) -> torch.Tensor:
        """Autoregressively train non-text codes through Adam's shared semantic Transformer."""
        if sequences.ndim != 2 or sequences.shape[1] < 3:
            raise ValueError("modal token sequences must be [batch, sequence>=3]")
        if sequences.min().item() < 0 or sequences.max().item() >= self.model.cfg.vocab:
            raise ValueError("modal token sequence contains an ID outside Adam's unified vocabulary")
        logits = self.model(sequences[:, :-1], causal=True)
        labels = sequences[:, 1:]
        return F.cross_entropy(logits.reshape(-1, self.model.cfg.vocab), labels.reshape(-1))

    def _pack_modal_sequence(self, code_ids: torch.Tensor, start_name: str, end_name: str) -> torch.Tensor:
        cfg = self.model.cfg
        b = code_ids.shape[0]
        bos = torch.full((b, 1), cfg.special_id(1), dtype=torch.long, device=code_ids.device)
        start = torch.full((b, 1), cfg.special_id(SPECIAL_TOKENS[start_name]), dtype=torch.long, device=code_ids.device)
        end = torch.full((b, 1), cfg.special_id(SPECIAL_TOKENS[end_name]), dtype=torch.long, device=code_ids.device)
        eos = torch.full((b, 1), cfg.special_id(2), dtype=torch.long, device=code_ids.device)
        return torch.cat((bos, start, code_ids.long(), end, eos), dim=1)

    def _image_loss(self, batch: Mapping[str, Any]) -> torch.Tensor:
        images = batch["images"].to(self.device, dtype=torch.float32)
        image_ids, latents, commitment = self.model.encode_image(images)
        reconstruction = self.model.decode_image(latents, images.shape[-2], images.shape[-1])
        jepa, _ = self.model.jepa_360_loss(images); self._last_jepa_loss = float(jepa.detach().float().cpu())
        unified_lm = self._shared_modal_token_loss(self._pack_modal_sequence(image_ids, "IMAGE_START", "IMAGE_END"))
        return F.mse_loss(reconstruction, images) + commitment + 0.5 * jepa + unified_lm

    def _audio_loss(self, batch: Mapping[str, Any]) -> torch.Tensor:
        mel = batch["log_mel"].to(self.device, dtype=torch.float32)
        audio_ids, latents, commitment, original = self.model.encode_audio(mel)
        reconstruction = F.smooth_l1_loss(self.model.decode_audio(latents, original[0]), mel)
        unified_lm = self._shared_modal_token_loss(self._pack_modal_sequence(audio_ids, "AUDIO_START", "AUDIO_END"))
        return reconstruction + commitment + unified_lm

    def _video_loss(self, batch: Mapping[str, Any]) -> torch.Tensor:
        frames = batch["frames"].to(self.device, dtype=torch.float32)
        encoded = self.model.encode_video(frames)
        losses = [encoded["codec_loss"]]
        batch_size = frames.shape[0]
        sequences: list[torch.Tensor] = []
        cfg = self.model.cfg
        for batch_index in range(batch_size):
            pieces = [torch.tensor([cfg.special_id(1), cfg.special_id(SPECIAL_TOKENS["VIDEO_START"])],
                                   dtype=torch.long, device=self.device)]
            for frame_index, frame_record in enumerate(encoded["frames"]):
                if frame_index:
                    motion_ids = encoded["motion"][frame_index - 1]["ids"][batch_index].reshape(-1)
                    pieces.append(torch.cat((motion_ids.new_tensor([cfg.special_id(SPECIAL_TOKENS["MOTION_START"])]),
                                             motion_ids,
                                             motion_ids.new_tensor([cfg.special_id(SPECIAL_TOKENS["MOTION_END"])]))))
                frame_ids = frame_record["ids"][batch_index].reshape(-1)
                pieces.append(torch.cat((frame_ids.new_tensor([cfg.special_id(SPECIAL_TOKENS["VIDEO_FRAME"])]),
                                         frame_ids,
                                         frame_ids.new_tensor([cfg.special_id(SPECIAL_TOKENS["IMAGE_END"])]))))
            pieces.append(torch.tensor([cfg.special_id(SPECIAL_TOKENS["VIDEO_END"]), cfg.special_id(2)],
                                       dtype=torch.long, device=self.device))
            sequences.append(torch.cat(pieces))
        if len({row.numel() for row in sequences}) != 1:
            raise ValueError("video samples in a micro-batch must have equal frame counts and token lengths")
        unified_lm = self._shared_modal_token_loss(torch.stack(sequences))
        for index, frame in enumerate(frames.unbind(dim=1)):
            latents = encoded["frames"][index]["latents"]
            losses.append(F.smooth_l1_loss(self.model.decode_image(latents, frame.shape[-2], frame.shape[-1]), frame))
            if index:
                delta = frame - frames[:, index - 1]
                motion_latents = encoded["motion"][index - 1]["latents"]
                motion_patches = self.model.vision_patch_decode(motion_latents)
                motion = torch.tanh(_unpatchify(motion_patches, frame.shape[-2], frame.shape[-1], self.model.cfg.patch))
                # Motion is trained against the observed adjacent-frame delta.
                # Do not add an accidental self-MSE term (which is always zero).
                losses.append(F.smooth_l1_loss(motion, delta))
        return torch.stack(losses).mean() + unified_lm

    def train_joint_step(self, batches: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
        # Re-check at the lowest public optimizer-update boundary. A caller must
        # not be able to bypass a revoked owner authorization by invoking this
        # method directly after constructing a trainer.
        if not training_authorized(True):
            raise PermissionError("training authorization is absent or was revoked; refusing optimizer update")
        if tuple(batches.keys()) != FAMILIES and set(batches) != set(FAMILIES):
            raise ValueError(f"joint step requires exactly these five families: {FAMILIES}")
        self.model.train(); self.optimizer.zero_grad(set_to_none=True); losses: dict[str, torch.Tensor] = {}
        use_amp = self.device.type == "cuda"
        dtype = torch.bfloat16 if use_amp and torch.cuda.is_bf16_supported() else torch.float16
        for family in FAMILIES:
            with torch.autocast(device_type=self.device.type, dtype=dtype, enabled=use_amp):
                if family in {"text", "tool"}: loss = self._language_loss(batches[family], include_tldm=True)
                elif family == "image": loss = self._image_loss(batches[family])
                elif family == "audio": loss = self._audio_loss(batches[family])
                else: loss = self._video_loss(batches[family])
                scaled = loss / len(FAMILIES)
            if self.scaler.is_enabled(): self.scaler.scale(scaled).backward()
            else: scaled.backward()
            losses[family] = loss.detach().float()
        if self.scaler.is_enabled(): self.scaler.unscale_(self.optimizer)
        grad_norm = torch.nn.utils.clip_grad_norm_(self.model.parameters(), self.max_grad_norm)
        if self.scaler.is_enabled():
            old_scale = self.scaler.get_scale(); self.scaler.step(self.optimizer); self.scaler.update()
            did_update = self.scaler.get_scale() >= old_scale
        else:
            if self._xm is not None:
                self._xm.optimizer_step(self.optimizer, barrier=True)
            else:
                self.optimizer.step()
            did_update = True
        if did_update:
            self.model.update_ema_teacher(); self.scheduler.step(); self.global_step += 1
        return {"global_step": self.global_step, "losses": {k: float(v.cpu()) for k, v in losses.items()},
                "mean_loss": float(torch.stack(list(losses.values())).mean().cpu()),
                "gradient_norm": float(grad_norm.detach().cpu()), "learning_rate": float(self.optimizer.param_groups[0]["lr"]),
                "optimizer": "AdamW", "optimizer_updates": int(did_update),
                "skipped_overflow_step": not did_update, "family_order": list(FAMILIES), "jepa_loss": self._last_jepa_loss, "tldm_loss": self._last_tldm_loss}

    def save(self, path: str | Path, data_state: Mapping[str, Any]) -> dict[str, Any]:
        if self._xm is not None:
            self._xm.mark_step()
        meta = save_checkpoint(
            path, self.model, self.optimizer, tokenizer_sha256=self.tokenizer_sha256,
            manifest_sha256=self.manifest.sha256, global_step=self.global_step,
            scheduler=self.scheduler, data_state=data_state,
            lineage={"run_id": self.run_id, "session": self.session,
                     "parent_checkpoint_sha256": self.parent_checkpoint_sha256},
        )
        self.parent_checkpoint_sha256 = meta["sha256"]
        self.session += 1
        return meta

    def resume(self, checkpoint_path: str | Path, loader: AdamMultiFamilyLoader) -> dict[str, Any]:
        if loader.manifest.sha256 != self.manifest.sha256 or loader.tokenizer.sha256 != self.tokenizer_sha256:
            raise ValueError("resume loader does not match this trainer's data/tokenizer contract")
        result = load_checkpoint(
            checkpoint_path, self.model, self.optimizer, tokenizer_sha256=self.tokenizer_sha256,
            manifest_sha256=self.manifest.sha256, scheduler=self.scheduler, restore_rng=True,
        )
        loader.load_state_dict(result["data_state"])
        self.global_step = int(result["global_step"])
        lineage = result.get("lineage") or {}
        if lineage.get("run_id"):
            self.run_id = str(lineage["run_id"])
        self.session = int(lineage.get("session", 1)) + 1
        self.parent_checkpoint_sha256 = result["checkpoint_sha256"]
        return result

    @torch.no_grad()
    def evaluate(self, loader: AdamMultiFamilyLoader, batches: int = 4) -> dict[str, float]:
        """Held-out loss per family on the first `batches` of a VALIDATION loader. Reads only: no gradient, no EMA update, the data cursor of training is untouched."""
        if loader.split == "train":
            raise ValueError("evaluation needs a held-out loader")
        rng = torch.get_rng_state()
        cursor = loader.state_dict()
        was_training = self.model.training
        self.model.eval()
        totals = {family: 0.0 for family in FAMILIES}
        try:
            torch.manual_seed(0)                       # the masked (T-LDM) terms draw the same masks every time: two readings are comparable
            for _ in range(batches):
                for family, batch in loader.next_joint_micro_batches(batch_size=1).items():
                    if family in {"text", "tool"}: loss = self._language_loss(batch, include_tldm=False)
                    elif family == "image": loss = self._image_loss(batch)
                    elif family == "audio": loss = self._audio_loss(batch)
                    else: loss = self._video_loss(batch)
                    totals[family] += float(loss.detach().float())
        finally:
            loader.load_state_dict(cursor)
            torch.set_rng_state(rng)
            self.model.train(was_training)
        return {family: total / batches for family, total in totals.items()}

    def load_weights_only(self, checkpoint_path: str | Path) -> int:
        """Keep the trained weights when the data or tokenizer changed: a fresh optimizer and data cursor, the step count goes on."""
        payload = torch.load(Path(checkpoint_path), map_location="cpu", weights_only=True)
        self.model.load_state_dict(payload["model"])
        self.global_step = int(payload.get("global_step") or 0)
        return self.global_step

    def train_steps(self, loader: AdamMultiFamilyLoader, steps: int, *,
                    checkpoint_dir: str | Path, checkpoint_every: int = 1,
                    batch_size: int = 1, max_seconds: float = 0.0) -> list[dict[str, Any]]:
        """Run only after constructor approval; save resumable lineage at each interval."""
        if loader.split != "train" or loader.manifest.sha256 != self.manifest.sha256:
            raise ValueError("training requires the verified TRAIN loader for this exact manifest")
        if steps < 1 or checkpoint_every < 1 or batch_size < 1:
            raise ValueError("steps, checkpoint_every and batch_size must be positive")
        out = Path(checkpoint_dir).resolve(); out.mkdir(parents=True, exist_ok=True)
        history: list[dict[str, Any]] = []
        started = time.monotonic()
        for index in range(steps):
            if max_seconds and history and time.monotonic() - started >= max_seconds:
                path = out / f"adam-step-{self.global_step:08d}.pt"       # stop on our own terms: a session killed from outside loses everything since the last save
                if not path.exists():
                    history[-1]["checkpoint"] = self.save(path, loader.state_dict())
                break
            if not training_authorized(True):
                raise PermissionError("training authorization was revoked; stopping before the next update")
            metrics = self.train_joint_step(loader.next_joint_micro_batches(batch_size=batch_size))
            jepa_str = f"{metrics['jepa_loss']:.4f}" if metrics.get('jepa_loss') is not None else "n/a"
            tldm_str = f"{metrics['tldm_loss']:.4f}" if metrics.get('tldm_loss') is not None else "n/a"
            print(f"[step {self.global_step}] mean_loss={metrics.get('mean_loss', 0.0):.4f} grad={metrics.get('gradient_norm', 0.0):.4f} jepa={jepa_str} tldm={tldm_str} losses={metrics.get('losses', {})}", flush=True)
            history.append(metrics)
            if self.global_step % checkpoint_every == 0 or index == steps - 1:
                path = out / f"adam-step-{self.global_step:08d}.pt"
                metrics["checkpoint"] = self.save(path, loader.state_dict())
                old_ckpts = sorted(Path(checkpoint_dir).glob("adam-step-*.pt"))
                for old_ckpt in old_ckpts[:-2]:
                    try:
                        old_ckpt.unlink()
                    except OSError:
                        pass
        return history


__all__ = ["AdamManifest", "AdamMultiFamilyLoader", "AdamJointTrainer", "FAMILIES", "SPLITS"]
