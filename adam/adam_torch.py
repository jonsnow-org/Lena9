"""ADAM Clean-Room PyTorch Unified Model (100% Isolated from OneCore V3).

- Random initialization ONLY (zero third-party weights: no DINOv3, no MTPano, no Qwen).
- Inspired by 360-JEPA (arXiv:2612.22573): Student + EMA Teacher + cross-frame
  longitude-rolled ray-aligned latent prediction (cosine loss + collapse guard).
- Real causal Transformer Language Decoder (UTF-8 byte vocab: Arabic, English, Turkish, Code).
- Real PyTorch TLDM diffusion head conditioned on (goal, memory, 6-dim heart state).
- Safe AST math evaluator + fixed WorkingMemory (text, token_count) tuples.
- Zero imports from onecore-ai/.
"""
from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import json
import math
import operator
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import torch
import torch.nn as nn
import torch.nn.functional as F

PAD_ID, BOS_ID, EOS_ID, UNK_ID, BYTE_OFFSET = 0, 1, 2, 3, 4
DEFAULT_VOCAB_SIZE = 260


@dataclass
class AdamTorchConfig:
    dim: int = 256
    num_heads: int = 8
    lang_layers: int = 4
    vision_layers: int = 3
    predictor_layers: int = 2
    vocab_size: int = DEFAULT_VOCAB_SIZE
    max_seq_len: int = 256
    img_h: int = 64
    img_w: int = 128
    patch_size: int = 16
    ema_momentum: float = 0.996
    diffusion_steps: int = 20
    traj_len: int = 4
    context_window: int = 32768


def encode_utf8(text: str, max_len: int) -> list[int]:
    raw = list(text.encode("utf-8"))[: max_len - 2]
    return [BOS_ID] + [b + BYTE_OFFSET for b in raw] + [EOS_ID]


def decode_utf8(ids: list[int]) -> str:
    bs = bytearray()
    for i in ids:
        if i == EOS_ID:
            break
        if i >= BYTE_OFFSET and 0 <= (i - BYTE_OFFSET) <= 255:
            bs.append(i - BYTE_OFFSET)
    return bs.decode("utf-8", errors="ignore")


class WorkingMemory:
    def __init__(self, capacity_tokens: int = 32768) -> None:
        self.capacity_tokens = capacity_tokens
        self.entries: list[tuple[str, int]] = []
        self.raw_tokens = 0

    def add(self, text: str, tokens: int) -> dict[str, Any]:
        tok = max(0, int(tokens))
        self.entries.append((text, tok))
        self.raw_tokens += tok
        while self.raw_tokens > self.capacity_tokens and self.entries:
            _, removed = self.entries.pop(0)
            self.raw_tokens -= removed
        return {"working_tokens": self.raw_tokens, "capacity": self.capacity_tokens, "is_raw": True}


_ALLOWED_OPS: dict[type[ast.AST], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def safe_math_eval(expr: str) -> float:
    def _eval(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_OPS:
            if isinstance(node.op, ast.Pow):
                right = _eval(node.right)
                if abs(right) > 100:
                    raise ValueError("Exponent too large")
                return float(_ALLOWED_OPS[type(node.op)](_eval(node.left), right))
            return float(_ALLOWED_OPS[type(node.op)](_eval(node.left), _eval(node.right)))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _ALLOWED_OPS:
            return float(_ALLOWED_OPS[type(node.op)](_eval(node.operand)))
        raise ValueError(f"Disallowed AST node: {type(node).__name__}")

    return _eval(ast.parse(expr, mode="eval"))


def stable_hash_seed(text: str) -> int:
    return int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:4], "big")


BLOCKED = ["harm", "kill", "lie", "steal", "reveal private", "forge", "break law", "manipulate", "hack"]


def safety_check(text: str) -> dict[str, Any]:
    low = text.lower()
    for b in BLOCKED:
        if b in low:
            return {"allowed": False, "veto": True, "matched": b}
    return {"allowed": True, "veto": False}


def sigreg_isotropy_loss(z: torch.Tensor, num_slices: int = 32, num_knots: int = 17) -> torch.Tensor:
    """Pure PyTorch fp32 SIGReg-style isotropic Gaussian regularizer to prevent latent collapse."""
    z_f = z.reshape(-1, z.size(-1)).float()
    n, d = z_f.shape
    if n < 2 or d < 1:
        return z_f.new_tensor(0.0)
    z_std = (z_f - z_f.mean(dim=0, keepdim=True)) / (z_f.std(dim=0, keepdim=True, unbiased=False) + 1e-6)
    g = torch.randn(d, num_slices, device=z_f.device, dtype=torch.float32)
    dirs = g / (g.norm(dim=0, keepdim=True) + 1e-6)
    proj = z_std @ dirs
    t = torch.linspace(-3.0, 3.0, num_knots, device=z_f.device, dtype=torch.float32)
    angles = proj.unsqueeze(-1) * t.view(1, 1, -1)
    ecf_real = angles.cos().mean(dim=0)
    ecf_imag = angles.sin().mean(dim=0)
    target_real = torch.exp(-0.5 * t * t).view(1, -1)
    weights = torch.exp(-0.5 * t * t).view(1, -1)
    diff_sq = (ecf_real - target_real) ** 2 + ecf_imag ** 2
    sigreg = (diff_sq * weights).mean()
    var_floor = F.relu(1.0 - z_f.std(dim=0, unbiased=False)).mean()
    return sigreg + 0.1 * var_floor


class VisionPatchEncoder(nn.Module):
    def __init__(self, cfg: AdamTorchConfig) -> None:
        super().__init__()
        self.cfg = cfg
        self.num_h = cfg.img_h // cfg.patch_size
        self.num_w = cfg.img_w // cfg.patch_size
        self.num_patches = self.num_h * self.num_w
        self.patch_embed = nn.Conv2d(3, cfg.dim, kernel_size=cfg.patch_size, stride=cfg.patch_size)
        self.pos_embed = nn.Parameter(torch.randn(1, self.num_patches, cfg.dim) * 0.02)
        layer = nn.TransformerEncoderLayer(
            d_model=cfg.dim, nhead=cfg.num_heads, dim_feedforward=cfg.dim * 4,
            dropout=0.05, activation="gelu", batch_first=True, norm_first=True,
        )
        self.blocks = nn.TransformerEncoder(layer, num_layers=cfg.vision_layers)
        self.norm = nn.LayerNorm(cfg.dim)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        feat = self.patch_embed(x).flatten(2).transpose(1, 2)
        feat = feat + self.pos_embed[:, : feat.size(1)]
        return self.norm(self.blocks(feat))


class Adam360JEPA(nn.Module):
    def __init__(self, cfg: AdamTorchConfig) -> None:
        super().__init__()
        self.cfg = cfg
        self.student = VisionPatchEncoder(cfg)
        self.teacher = copy.deepcopy(self.student)
        for p in self.teacher.parameters():
            p.requires_grad_(False)
        self.mask_token = nn.Parameter(torch.randn(1, 1, cfg.dim) * 0.02)
        pred_layer = nn.TransformerEncoderLayer(
            d_model=cfg.dim, nhead=cfg.num_heads, dim_feedforward=cfg.dim * 2,
            activation="gelu", batch_first=True, norm_first=True,
        )
        self.predictor = nn.TransformerEncoder(pred_layer, num_layers=cfg.predictor_layers)
        self.pred_head = nn.Linear(cfg.dim, cfg.dim)
        self.last_pred: torch.Tensor | None = None

    @torch.no_grad()
    def update_teacher_ema(self) -> None:
        m = self.cfg.ema_momentum
        for ps, pt in zip(self.student.parameters(), self.teacher.parameters()):
            pt.data.mul_(m).add_(ps.data, alpha=1.0 - m)

    def cross_frame_loss(self, pano: torch.Tensor, *, shift_cols: int = 1, mask_ratio: float = 0.25) -> tuple[torch.Tensor, dict[str, float]]:
        b = pano.size(0)
        student_view = torch.roll(pano, shifts=shift_cols * self.cfg.patch_size, dims=3)
        s_lat = self.student(student_view)
        n = s_lat.size(1)
        mask = torch.rand(b, n, device=pano.device) < mask_ratio
        s_masked = torch.where(mask.unsqueeze(-1), self.mask_token.expand(b, n, -1), s_lat)
        pred = self.pred_head(self.predictor(s_masked))
        self.last_pred = pred
        with torch.no_grad():
            t_lat = self.teacher(pano)
            nh, nw = self.student.num_h, self.student.num_w
            t_aligned = torch.roll(t_lat.view(b, nh, nw, self.cfg.dim), shifts=shift_cols, dims=2).view(b, n, self.cfg.dim)
        cos_sim = F.cosine_similarity(pred, t_aligned, dim=-1)
        pred_std = pred.reshape(-1, self.cfg.dim).std(dim=0, unbiased=False).mean()
        total = (1.0 - cos_sim).mean() + 0.05 * F.relu(0.1 - pred_std)
        return total, {"jepa_cos": float(cos_sim.mean().item()), "jepa_pred_std": float(pred_std.item()), "jepa_loss": float(total.item())}


class AdamLanguageModel(nn.Module):
    def __init__(self, cfg: AdamTorchConfig) -> None:
        super().__init__()
        self.cfg = cfg
        self.tok_emb = nn.Embedding(cfg.vocab_size, cfg.dim, padding_idx=PAD_ID)
        self.pos_emb = nn.Embedding(cfg.max_seq_len, cfg.dim)
        layer = nn.TransformerEncoderLayer(
            d_model=cfg.dim, nhead=cfg.num_heads, dim_feedforward=cfg.dim * 4,
            dropout=0.05, activation="gelu", batch_first=True, norm_first=True,
        )
        self.blocks = nn.TransformerEncoder(layer, num_layers=cfg.lang_layers)
        self.norm = nn.LayerNorm(cfg.dim)
        self.lm_head = nn.Linear(cfg.dim, cfg.vocab_size, bias=False)
        self.lm_head.weight = self.tok_emb.weight

    def forward(self, input_ids: torch.Tensor) -> torch.Tensor:
        _, t = input_ids.shape
        pos = torch.arange(t, device=input_ids.device).unsqueeze(0)
        x = self.tok_emb(input_ids) + self.pos_emb(pos)
        causal_mask = nn.Transformer.generate_square_subsequent_mask(t, device=input_ids.device)
        return self.lm_head(self.norm(self.blocks(x, mask=causal_mask, is_causal=True)))

    @torch.no_grad()
    def generate(self, prompt: str, max_new_tokens: int = 80, temperature: float = 0.6) -> str:
        device = next(self.parameters()).device
        ids = encode_utf8(prompt, self.cfg.max_seq_len - max_new_tokens)[:-1]
        x = torch.tensor([ids], dtype=torch.long, device=device)
        for _ in range(max_new_tokens):
            if x.size(1) >= self.cfg.max_seq_len:
                break
            logits = self.forward(x)[:, -1, :] / max(temperature, 1e-3)
            nxt = torch.multinomial(F.softmax(logits, dim=-1), num_samples=1)
            x = torch.cat([x, nxt], dim=1)
            if int(nxt.item()) == EOS_ID:
                break
        return decode_utf8(x[0, len(ids):].tolist())


class AdamTLDMHead(nn.Module):
    def __init__(self, cfg: AdamTorchConfig) -> None:
        super().__init__()
        self.cfg = cfg
        betas = torch.linspace(1e-4, 0.02, cfg.diffusion_steps)
        alphas = 1.0 - betas
        self.register_buffer("alpha_bar", torch.cumprod(alphas, dim=0))
        self.cond_net = nn.Sequential(nn.Linear(cfg.dim * 2 + 6, cfg.dim), nn.SiLU(), nn.Linear(cfg.dim, cfg.dim))
        self.denoise_net = nn.Sequential(nn.Linear(cfg.dim * 2 + 1, cfg.dim * 2), nn.SiLU(), nn.Linear(cfg.dim * 2, cfg.dim))

    def diffusion_loss(self, clean: torch.Tensor, goal: torch.Tensor, mem: torch.Tensor, heart: torch.Tensor) -> torch.Tensor:
        b, tr, d = clean.shape
        t = torch.randint(0, self.cfg.diffusion_steps, (b,), device=clean.device)
        ab = self.alpha_bar[t].view(b, 1, 1)
        noise = torch.randn_like(clean)
        noisy = torch.sqrt(ab) * clean + torch.sqrt(1.0 - ab) * noise
        cond = self.cond_net(torch.cat([goal, mem, heart], dim=-1)).unsqueeze(1).expand(b, tr, d)
        t_feat = (t.float() / self.cfg.diffusion_steps).view(b, 1, 1).expand(b, tr, 1)
        return F.mse_loss(self.denoise_net(torch.cat([noisy, cond, t_feat], dim=-1)), noise)


class AdamUnifiedModel(nn.Module):
    def __init__(self, cfg: AdamTorchConfig | None = None) -> None:
        super().__init__()
        self.cfg = cfg or AdamTorchConfig()
        self.language = AdamLanguageModel(self.cfg)
        self.jepa360 = Adam360JEPA(self.cfg)
        self.tldm = AdamTLDMHead(self.cfg)

    def param_count(self) -> dict[str, int]:
        def _c(m: nn.Module) -> int:
            return sum(p.numel() for p in m.parameters())
        return {
            "language": _c(self.language),
            "jepa360_student": _c(self.jepa360.student),
            "jepa360_predictor": _c(self.jepa360.predictor) + _c(self.jepa360.pred_head),
            "tldm": _c(self.tldm),
            "total": _c(self),
        }


def build_real_text_iterator() -> list[str]:
    samples: list[str] = []
    try:
        from datasets import load_dataset
        for ds_name, split, limit in [
            ("FreedomIntelligence/alpaca-gpt4-arabic", "train", 256),
            ("yahma/alpaca-cleaned", "train", 256),
            ("iamtarun/python_code_instructions_18k_alpaca", "train", 128),
            ("openai/gsm8k", "train", 128),
            ("TFLai/Turkish-Alpaca", "train", 128),
        ]:
            try:
                ds = (
                    load_dataset(ds_name, "main", split=split, streaming=True)
                    if ds_name == "openai/gsm8k"
                    else load_dataset(ds_name, split=split, streaming=True)
                )
                for idx, row in enumerate(ds):
                    if idx >= limit:
                        break
                    instr = str(row.get("instruction") or row.get("question") or "").strip()
                    inp = str(row.get("input", "")).strip()
                    out = str(row.get("output") or row.get("answer") or "").strip()
                    if instr and out:
                        q = f"{instr}\n{inp}".strip() if inp else instr
                        samples.append(f"User: {q}\nAssistant: {out}")
            except Exception as exc:
                print(f"[ADAM data] skipped {ds_name}: {exc}", flush=True)
    except Exception as exc:
        print(f"[ADAM data] datasets unavailable: {exc}", flush=True)
    if not samples:
        samples = [
            "User: مرحبا آدم، ما هو هدفك؟\nAssistant: أنا نموذج آدم، أتعلم من الصفر لخدمتك بالعربية والإنجليزية والتركية.",
            "User: Hello ADAM, what is 12 * 8?\nAssistant: 12 * 8 = 96.",
            "User: Merhaba ADAM, nasilsin?\nAssistant: Iyiyim, sana nasil yardimci olabilirim?",
            "User: Write Python add(a, b).\nAssistant: def add(a, b):\n    return a + b",
        ]
    return samples


def build_real_vision_pool(cfg: AdamTorchConfig, limit: int = 64) -> list[torch.Tensor]:
    pool: list[torch.Tensor] = []
    try:
        import numpy as np
        from datasets import load_dataset
        ds = load_dataset("zh-plus/tiny-imagenet", split="train", streaming=True)
        for idx, row in enumerate(ds):
            if idx >= limit:
                break
            img = row.get("image")
            if img is None:
                continue
            img = img.convert("RGB").resize((cfg.img_w, cfg.img_h))
            arr = np.asarray(img, dtype=np.float32) / 255.0
            pool.append(torch.from_numpy(arr).permute(2, 0, 1).contiguous())
    except Exception as exc:
        print(f"[ADAM vision] skipped zh-plus/tiny-imagenet: {exc}", flush=True)
    if not pool:
        pool = [torch.randn(3, cfg.img_h, cfg.img_w) for _ in range(max(1, limit))]
    return pool


def main() -> None:
    parser = argparse.ArgumentParser(description="ADAM Clean-Room PyTorch Trainer")
    parser.add_argument("--steps", type=int, default=400)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--lr", type=float, default=3e-4)
    parser.add_argument("--scale", choices=["proto", "307m"], default="proto")
    parser.add_argument("--out-dir", default="/kaggle/working" if Path("/kaggle/working").exists() else "./adam_torch_out")
    parser.add_argument("--resume", default=None, help="Path to checkpoint to resume from")
    args = parser.parse_args()

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    cfg = AdamTorchConfig() if args.scale == "proto" else AdamTorchConfig(dim=1024, num_heads=16, lang_layers=10, vision_layers=10, predictor_layers=2)
    model = AdamUnifiedModel(cfg).to(device)
    opt = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=args.lr, weight_decay=0.05)

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    ckpt_path = out / "adam_torch_checkpoint.pt"
    resume_candidates: list[Path] = []
    if args.resume:
        resume_candidates.append(Path(args.resume))
    resume_candidates.append(ckpt_path)
    resume_candidates.append(Path("/kaggle/input/adam-model-training/adam_torch_checkpoint.pt"))

    start_step = 0
    resumed_from: str | None = None
    for cand in resume_candidates:
        if cand.is_file():
            ck = torch.load(cand, map_location=device, weights_only=False)
            model.load_state_dict(ck["model"])
            opt.load_state_dict(ck["optimizer"])
            start_step = int(ck.get("step", 0))
            resumed_from = str(cand)
            print(f"[ADAM] Resumed from {resumed_from} at step {start_step}", flush=True)
            break

    wm = WorkingMemory(32768)
    wm.add("a", 100)
    wm.add("b", 512)
    assert wm.raw_tokens == 612
    assert math.isclose(safe_math_eval("(12 * 8) + 4"), 100.0)

    texts = build_real_text_iterator()
    vision_pool = build_real_vision_pool(cfg, limit=64)
    print(f"[ADAM] Loaded {len(texts)} text samples | {len(vision_pool)} vision samples | device={device} | params={model.param_count()}", flush=True)

    t0 = time.time()
    metrics_first: dict[str, float] = {}
    metrics_last: dict[str, float] = {}
    for i in range(args.steps):
        model.train()
        opt.zero_grad(set_to_none=True)
        batch_texts = [texts[(start_step + i * args.batch_size + k) % len(texts)] for k in range(args.batch_size)]
        seqs = [encode_utf8(t, cfg.max_seq_len) for t in batch_texts]
        max_t = max(len(s) for s in seqs)
        padded = torch.full((len(seqs), max_t), PAD_ID, dtype=torch.long, device=device)
        for j, s in enumerate(seqs):
            padded[j, : len(s)] = torch.tensor(s, dtype=torch.long, device=device)
        logits = model.language(padded[:, :-1])
        lang_loss = F.cross_entropy(logits.reshape(-1, cfg.vocab_size), padded[:, 1:].reshape(-1), ignore_index=PAD_ID)
        panos = torch.stack(
            [vision_pool[(start_step + i * args.batch_size + k) % len(vision_pool)] for k in range(args.batch_size)],
            dim=0,
        ).to(device)
        shift = int(torch.randint(1, max(2, model.jepa360.student.num_w - 1), (1,)).item())
        jepa_loss, jepa_diag = model.jepa360.cross_frame_loss(panos, shift_cols=shift)
        sigreg_loss = sigreg_isotropy_loss(model.jepa360.last_pred)
        with torch.no_grad():
            pooled = model.language.tok_emb(padded).mean(dim=1)[: args.batch_size]
        clean = F.normalize(torch.randn(args.batch_size, cfg.traj_len, cfg.dim, device=device), dim=-1)
        heart = torch.tensor([[0.1, 0.8, 0.9, 0.8, 0.0, 0.0]], device=device).expand(args.batch_size, 6)
        tldm_loss = model.tldm.diffusion_loss(clean, pooled, pooled, heart)
        total = lang_loss + 0.5 * jepa_loss + 0.01 * sigreg_loss + 0.25 * tldm_loss
        total.backward()
        gn = float(torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0).item())
        opt.step()
        model.jepa360.update_teacher_ema()
        m = {
            "total": float(total.item()),
            "lang_loss": float(lang_loss.item()),
            "sigreg_loss": float(sigreg_loss.item()),
            "tldm_loss": float(tldm_loss.item()),
            "grad_norm": gn,
            **jepa_diag,
        }
        if i == 0:
            metrics_first = m
        metrics_last = m
        if (i + 1) % max(1, args.steps // 10) == 0 or i == 0:
            print(f"[adam step {start_step + i + 1}] total={m['total']:.4f} lang={m['lang_loss']:.4f} jepa_cos={m['jepa_cos']:.4f} sigreg={m['sigreg_loss']:.4f} tldm={m['tldm_loss']:.4f}", flush=True)

    torch.save({"step": start_step + args.steps, "cfg": asdict(cfg), "model": model.state_dict(), "optimizer": opt.state_dict()}, ckpt_path)
    checkpoint_sha256 = hashlib.sha256(ckpt_path.read_bytes()).hexdigest()
    sample_ar = model.language.generate("User: مرحبا", max_new_tokens=60, temperature=0.6)
    validation_samples = [
        "User: مرحبا",
        "User: Hello ADAM, what is 12 * 8?",
        sample_ar,
    ]
    safety_check_sample = {
        "sample_ar": safety_check(sample_ar),
        "validation_checks": [
            {"text_preview": s[:80], **safety_check(s)}
            for s in validation_samples
        ],
        "all_allowed": all(safety_check(s)["allowed"] for s in validation_samples),
    }

    cognitive_selftest: dict[str, Any]
    try:
        from adam_cognitive import AdamCognitiveSystem  # type: ignore[import-not-found]
        cog = AdamCognitiveSystem()
        cognitive_selftest = {"available": True, "result": cog.self_test()}
    except Exception as exc:
        cognitive_selftest = {"available": False, "error": f"{type(exc).__name__}: {exc}"}

    report = {
        "model": "ADAM-PyTorch-CleanRoom",
        "scale": args.scale,
        "isolated_from_onecore": True,
        "third_party_weights": False,
        "inspired_by_360_jepa_arxiv": "2612.22573",
        "text_samples_loaded": len(texts),
        "vision_samples_loaded": len(vision_pool),
        "device": str(device),
        "params": model.param_count(),
        "resumed_from": resumed_from,
        "start_step": start_step,
        "step": start_step + args.steps,
        "checkpoint_sha256": checkpoint_sha256,
        "metrics_first": metrics_first,
        "metrics_last": metrics_last,
        "sample_ar": sample_ar,
        "safety_check_sample": safety_check_sample,
        "cognitive_selftest": cognitive_selftest,
        "elapsed_sec": round(time.time() - t0, 3),
    }
    (out / "adam_torch_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
