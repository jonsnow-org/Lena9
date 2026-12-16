from __future__ import annotations

from dataclasses import dataclass
import torch
import torch.nn as nn


@dataclass(frozen=True)
class SIGRegConfig:
    num_projections: int = 1024
    knots: int = 17
    t_max: float = 3.0
    lambda_reg: float = 0.02
    eps: float = 1e-6


class SIGRegLoss(nn.Module):
    """Sketched Isotropic Gaussian Regularization (SIGReg) in fp32.

    Inspired by INTACT/JEPA to prevent representation collapse across
    multimodal latents during post-60k alignment without modifying core.py.
    """

    def __init__(self, config: SIGRegConfig | None = None) -> None:
        super().__init__()
        self.config = config or SIGRegConfig()
        if self.config.num_projections < 1:
            raise ValueError("num_projections must be >= 1")
        if self.config.knots < 2:
            raise ValueError("knots must be >= 2")
        if self.config.t_max <= 0:
            raise ValueError("t_max must be > 0")
        if self.config.lambda_reg < 0:
            raise ValueError("lambda_reg must be >= 0")

        t_grid = torch.linspace(0.0, float(self.config.t_max), self.config.knots, dtype=torch.float32)
        target_cf = torch.exp(-0.5 * (t_grid ** 2))
        self.register_buffer("t_grid", t_grid, persistent=False)
        self.register_buffer("target_cf", target_cf, persistent=False)

    def forward(self, latents: torch.Tensor, *, generator: torch.Generator | None = None) -> torch.Tensor:
        if latents.ndim < 2:
            raise ValueError(f"Expected latents with ndim >= 2, got shape {tuple(latents.shape)}")
        z = latents.reshape(-1, latents.shape[-1]).float()
        n_samples, dim = z.shape
        if n_samples < 2:
            return z.sum() * 0.0

        proj = torch.randn(dim, self.config.num_projections, device=z.device, dtype=torch.float32, generator=generator)
        proj = proj / proj.norm(dim=0, keepdim=True).clamp_min(self.config.eps)

        u = z @ proj
        t_grid = self.t_grid.to(device=z.device, dtype=torch.float32)
        target_cf = self.target_cf.to(device=z.device, dtype=torch.float32)

        phases = u.unsqueeze(-1) * t_grid
        ecf_real = torch.cos(phases).mean(dim=0)
        ecf_imag = torch.sin(phases).mean(dim=0)

        err = (ecf_real - target_cf) ** 2 + (ecf_imag ** 2)
        weighted = err * target_cf
        integral = torch.trapezoid(weighted, t_grid, dim=-1)
        return integral.mean()


def compute_latent_isotropy_diagnostics(
    latents: torch.Tensor,
    *,
    num_projections: int = 256,
) -> dict[str, float]:
    with torch.no_grad():
        z = latents.reshape(-1, latents.shape[-1]).float()
        if z.shape[0] < 2:
            return {
                "sigreg_loss": 0.0,
                "mean_norm": float(z.norm(dim=-1).mean().item()) if z.shape[0] == 1 else 0.0,
                "std_norm": 0.0,
                "per_dim_std_min": 0.0,
                "per_dim_std_mean": 0.0,
                "effective_rank_proxy": 0.0,
            }
        loss_fn = SIGRegLoss(SIGRegConfig(num_projections=num_projections))
        sigreg_val = float(loss_fn(z).item())
        norms = z.norm(dim=-1)
        per_dim_std = z.std(dim=0, unbiased=False)
        cov_diag = per_dim_std ** 2
        total_var = float(cov_diag.sum().item())
        eff_rank = float((total_var ** 2) / max(float((cov_diag ** 2).sum().item()), 1e-12)) if total_var > 0 else 0.0
        return {
            "sigreg_loss": sigreg_val,
            "mean_norm": float(norms.mean().item()),
            "std_norm": float(norms.std(unbiased=False).item()),
            "per_dim_std_min": float(per_dim_std.min().item()),
            "per_dim_std_mean": float(per_dim_std.mean().item()),
            "effective_rank_proxy": eff_rank,
        }
