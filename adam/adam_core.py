from __future__ import annotations
import argparse, hashlib, json, os, time
from pathlib import Path
import numpy as np

def stable_hash_seed(text: str) -> int:
    """Return a deterministic 32-bit unsigned seed from text using SHA-256."""
    return int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:8], 16)

class AdamConfig:
    def __init__(self, dim: int = 256, layers: int = 6, vocab: int = 42256, traj_len: int = 4, diffusion_steps: int = 20, context_window: int = 32768) -> None:
        self.dim, self.layers, self.vocab, self.traj_len, self.diffusion_steps, self.context_window = dim, layers, vocab, traj_len, diffusion_steps, context_window
    def calculate_params(self) -> dict[str, int]:
        vision_patch = 768 * self.dim + self.dim
        one_layer = 12 * self.dim * self.dim
        tldm = (self.dim + 256) * self.dim + self.dim + (self.dim + self.dim + 6) * self.dim
        predictors = 6 * ((self.dim + 3) * 512 + 512 + 512 * self.dim + self.dim)
        embeddings = self.vocab * self.dim
        jepa = 2 * self.dim * self.dim
        total = vision_patch + 2 * self.layers * one_layer + tldm + predictors + embeddings + jepa
        return {"jepa": int(jepa), "tldm": int(tldm), "total": int(total)}

class AdamTLDM:
    def __init__(self, cfg: AdamConfig) -> None:
        self.cfg, self.dim, self.traj_len, self.steps = cfg, cfg.dim, cfg.traj_len, cfg.diffusion_steps
        self.betas = np.linspace(0.0001, 0.02, self.steps)
        self.alphas = 1.0 - self.betas
        self.alpha_bar = np.cumprod(self.alphas)
        self.W = np.random.randn(self.dim + 256, self.dim) * 0.02
        self.b = np.zeros(self.dim)
        self.W_cond = np.random.randn(self.dim + self.dim + 6, 256) * 0.02
        self.mW, self.vW, self.t_step = np.zeros_like(self.W), np.zeros_like(self.W), 0
        self.mb, self.vb = np.zeros_like(self.b), np.zeros_like(self.b)
    def layernorm(self, x: np.ndarray) -> np.ndarray:
        return (x - np.mean(x, axis=-1, keepdims=True)) / np.sqrt(np.var(x, axis=-1, keepdims=True) + 1e-5)
    def make_condition(self, goal: np.ndarray, mem: np.ndarray, heart: dict[str, float]) -> np.ndarray:
        h = np.array([heart.get("stress", 0.1), heart.get("trust", 0.8), heart.get("energy", 0.9), heart.get("calm", 0.8), heart.get("urgency", 0.0), heart.get("fatigue", 0.0)])
        return np.tanh(self.layernorm(np.concatenate([goal, mem, h]) @ self.W_cond))
    def predict_noise(self, x_t: np.ndarray, cond: np.ndarray, t: int) -> np.ndarray:
        inp = np.concatenate([x_t, np.tile(cond, (x_t.shape[0], 1))], axis=-1)
        return self.layernorm(inp) @ self.W + self.b + (t / self.steps) * 0.01
    def train_step(self, clean: np.ndarray, goal: np.ndarray, mem: np.ndarray, heart: dict[str, float], lr: float = 1e-3) -> float:
        self.t_step += 1
        t = int(np.random.randint(0, self.steps))
        noise = np.random.randn(*clean.shape)
        ab = self.alpha_bar[t]
        noisy = np.sqrt(ab) * clean + np.sqrt(1.0 - ab) * noise
        cond = self.make_condition(goal, mem, heart)
        pred = self.predict_noise(noisy, cond, t)
        loss = float(np.mean((pred - noise) ** 2))
        inp_n = self.layernorm(np.concatenate([noisy, np.tile(cond, (noisy.shape[0], 1))], axis=-1))
        err = 2.0 * (pred - noise) / (noisy.shape[0] * self.dim)
        grad = np.einsum("ij,ik->jk", inp_n, err)
        grad_b = np.sum(err, axis=0)
        gn = np.linalg.norm(grad)
        if gn > 1.0: grad = grad / gn
        gnb = np.linalg.norm(grad_b)
        if gnb > 1.0: grad_b = grad_b / gnb
        b1, b2, eps, wd = 0.9, 0.95, 1e-8, 0.1
        self.mW = b1 * self.mW + (1.0 - b1) * grad
        self.vW = b2 * self.vW + (1.0 - b2) * (grad ** 2)
        self.W -= lr * ((self.mW / (1.0 - b1 ** self.t_step)) / (np.sqrt(self.vW / (1.0 - b2 ** self.t_step)) + eps) + wd * self.W)
        self.mb = b1 * self.mb + (1.0 - b1) * grad_b
        self.vb = b2 * self.vb + (1.0 - b2) * (grad_b ** 2)
        self.b -= lr * ((self.mb / (1.0 - b1 ** self.t_step)) / (np.sqrt(self.vb / (1.0 - b2 ** self.t_step)) + eps))
        return loss
    def save(self, path: str) -> str:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        np.savez(path, W=self.W, b=self.b, W_cond=self.W_cond, mW=self.mW, vW=self.vW, mb=self.mb, vb=self.vb, t_step=np.array([self.t_step]))
        return path
    def load(self, path: str) -> bool:
        if not os.path.exists(path): return False
        d = np.load(path)
        self.W, self.b, self.W_cond, self.t_step = d["W"], d["b"], d["W_cond"], int(d["t_step"][0])
        if "mW" in d: self.mW = d["mW"]
        if "vW" in d: self.vW = d["vW"]
        if "mb" in d: self.mb = d["mb"]
        if "vb" in d: self.vb = d["vb"]
        return True

class AdamJepaPyramid:
    def __init__(self, cfg: AdamConfig) -> None:
        self.cfg, self.chunk_size, self.overlap, self.sub_chunk_size = cfg, cfg.context_window, 2048, 4096
        self.sub_chunks_per_chunk = self.chunk_size // self.sub_chunk_size
        self.W_enc = np.random.randn(cfg.dim, cfg.dim) * np.sqrt(2.0 / cfg.dim)
        self.W_pred = np.random.randn(cfg.dim, cfg.dim) * np.sqrt(2.0 / cfg.dim)
        self.b_enc = np.zeros(cfg.dim)
        self.m_enc, self.v_enc = np.zeros_like(self.W_enc), np.zeros_like(self.W_enc)
        self.mb_enc, self.vb_enc = np.zeros_like(self.b_enc), np.zeros_like(self.b_enc)
        self.m_pred, self.v_pred = np.zeros_like(self.W_pred), np.zeros_like(self.W_pred)
        self.jepa_step = 0
    def _sub_chunk_base(self, chunk_id: int, sub_id: int) -> np.ndarray:
        v = np.random.RandomState(stable_hash_seed(f"adam_chunk_{chunk_id}_{sub_id}")).randn(self.cfg.dim)
        return v / (np.linalg.norm(v) + 1e-9)
    def encode_chunk_to_latent(self, chunk_id: int) -> np.ndarray:
        subs = [np.tanh(self._sub_chunk_base(chunk_id, s) @ self.W_enc + self.b_enc) for s in range(self.sub_chunks_per_chunk)]
        subs = [v / (np.linalg.norm(v) + 1e-9) for v in subs]
        merged = np.mean(np.array(subs), axis=0)
        return merged / (np.linalg.norm(merged) + 1e-9)
    def train_jepa_step(self, chunk_id: int, lr: float = 1e-3) -> float:
        self.jepa_step += 1
        cur, target = self.encode_chunk_to_latent(chunk_id), self.encode_chunk_to_latent(chunk_id + 1)
        pred = np.tanh(cur @ self.W_pred)
        pred_centered = pred - np.mean(pred, axis=0)
        pred_var = float(np.mean(pred_centered ** 2))
        sigreg_guard = 0.01 * max(0.0, 0.1 - pred_var)
        loss = float(np.mean((pred - target) ** 2) + sigreg_guard)
        b1, b2, eps, wd = 0.9, 0.95, 1e-8, 0.1
        err_pred = 2.0 * (pred - target) / self.cfg.dim
        if pred_var < 0.1:
            err_pred = err_pred - (0.02 / self.cfg.dim) * pred_centered
        delta_pred = err_pred * (1.0 - pred ** 2)
        g_pred = np.outer(cur, delta_pred)
        gn = np.linalg.norm(g_pred)
        if gn > 1.0: g_pred = g_pred / gn
        self.m_pred, self.v_pred = b1 * self.m_pred + (1.0 - b1) * g_pred, b2 * self.v_pred + (1.0 - b2) * (g_pred ** 2)
        self.W_pred -= lr * ((self.m_pred / (1.0 - b1 ** self.jepa_step)) / (np.sqrt(self.v_pred / (1.0 - b2 ** self.jepa_step)) + eps) + wd * self.W_pred)
        mean_base = np.mean([self._sub_chunk_base(chunk_id, s) for s in range(self.sub_chunks_per_chunk)], axis=0)
        delta_enc = (delta_pred @ self.W_pred.T) * (1.0 - cur ** 2)
        g_enc = np.outer(mean_base, delta_enc)
        gn2 = np.linalg.norm(g_enc)
        if gn2 > 1.0: g_enc = g_enc / gn2
        self.m_enc, self.v_enc = b1 * self.m_enc + (1.0 - b1) * g_enc, b2 * self.v_enc + (1.0 - b2) * (g_enc ** 2)
        self.W_enc -= lr * ((self.m_enc / (1.0 - b1 ** self.jepa_step)) / (np.sqrt(self.v_enc / (1.0 - b2 ** self.jepa_step)) + eps) + wd * self.W_enc)
        gb_enc = delta_enc
        gnb = np.linalg.norm(gb_enc)
        if gnb > 1.0: gb_enc = gb_enc / gnb
        self.mb_enc, self.vb_enc = b1 * self.mb_enc + (1.0 - b1) * gb_enc, b2 * self.vb_enc + (1.0 - b2) * (gb_enc ** 2)
        self.b_enc -= lr * ((self.mb_enc / (1.0 - b1 ** self.jepa_step)) / (np.sqrt(self.vb_enc / (1.0 - b2 ** self.jepa_step)) + eps))
        return loss
    def train(self, steps: int = 5000, lr: float = 1e-3) -> dict[str, float | int | bool]:
        losses = [self.train_jepa_step(i % 30, lr=lr) for i in range(steps)]
        return {"steps": int(steps), "jepa_step_total": int(self.jepa_step), "loss_first": round(losses[0], 6), "loss_last": round(losses[-1], 6), "improved": bool(losses[-1] < losses[0])}
    def save(self, path: str) -> str:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        np.savez(path, W_enc=self.W_enc, W_pred=self.W_pred, b_enc=self.b_enc, m_enc=self.m_enc, v_enc=self.v_enc, mb_enc=self.mb_enc, vb_enc=self.vb_enc, m_pred=self.m_pred, v_pred=self.v_pred, jepa_step=np.array([self.jepa_step]))
        return path
    def load(self, path: str) -> bool:
        if not os.path.exists(path): return False
        d = np.load(path)
        self.W_enc, self.W_pred, self.b_enc, self.jepa_step = d["W_enc"], d["W_pred"], d["b_enc"], int(d["jepa_step"][0])
        if "m_enc" in d: self.m_enc = d["m_enc"]
        if "v_enc" in d: self.v_enc = d["v_enc"]
        if "mb_enc" in d: self.mb_enc = d["mb_enc"]
        if "vb_enc" in d: self.vb_enc = d["vb_enc"]
        if "m_pred" in d: self.m_pred = d["m_pred"]
        if "v_pred" in d: self.v_pred = d["v_pred"]
        return True

def main() -> None:
    parser = argparse.ArgumentParser(description="ADAM Isolated Kaggle Runner")
    parser.add_argument("--out-dir", default="/kaggle/working" if Path("/kaggle/working").exists() else "./adam_out")
    parser.add_argument("--jepa-steps", type=int, default=5000)
    parser.add_argument("--core-steps", type=int, default=9375)
    args = parser.parse_args()
    np.random.seed(42)
    t0, out = time.time(), Path(args.out_dir)
    ckpt_dir = out / "adam_checkpoints"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    cfg = AdamConfig(dim=256, layers=6)
    pyramid, tldm = AdamJepaPyramid(cfg), AdamTLDM(cfg)
    jepa_ckpt, tldm_ckpt = ckpt_dir / "adam_jepa_checkpoint.npz", ckpt_dir / "adam_tldm_checkpoint.npz"
    resumed_jepa, resumed_tldm = pyramid.load(str(jepa_ckpt)), tldm.load(str(tldm_ckpt))
    jepa_res = pyramid.train(steps=args.jepa_steps)
    pyramid.save(str(jepa_ckpt))
    heart = {"energy": 0.9, "stress": 0.1, "trust": 0.8, "calm": 0.8, "urgency": 0.0, "fatigue": 0.0}
    clean = np.random.randn(4, cfg.dim); clean /= np.linalg.norm(clean, axis=1, keepdims=True)
    goal = np.random.randn(cfg.dim); goal /= np.linalg.norm(goal) + 1e-9
    mem = np.random.randn(cfg.dim); mem /= np.linalg.norm(mem) + 1e-9
    core_losses = [tldm.train_step(clean, goal, mem, heart) for _ in range(args.core_steps)]
    tldm.save(str(tldm_ckpt))
    report = {"model": "ADAM", "isolated_from_onecore": True, "status": "ok", "params": cfg.calculate_params(), "context_window": cfg.context_window, "resumed_jepa": resumed_jepa, "resumed_tldm": resumed_tldm, "jepa": jepa_res, "core_tldm": {"steps": args.core_steps, "t_step_total": int(tldm.t_step), "loss_first": round(core_losses[0], 6), "loss_last": round(core_losses[-1], 6), "improved": bool(core_losses[-1] < core_losses[0])}, "elapsed_sec": round(time.time() - t0, 3)}
    (out / "adam_kaggle_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))

if __name__ == "__main__":
    main()
