from __future__ import annotations

import math
from pathlib import Path

import pytest
import torch

from onecore.v3.evaluation_contract import (
    GuardedVerificationConfig,
    aggregate_multi_seed_metrics,
    audit_eval_isolation,
    compute_file_sha256,
    select_guarded_candidate,
    verify_checkpoint_provenance,
)
from onecore.v3.sigreg import (
    SIGRegConfig,
    SIGRegLoss,
    compute_latent_isotropy_diagnostics,
)


def test_sigreg_distinguishes_isotropic_vs_collapsed_latents() -> None:
    torch.manual_seed(42)
    loss_fn = SIGRegLoss(SIGRegConfig(num_projections=256, knots=17))

    isotropic = torch.randn(256, 32, dtype=torch.float32)
    collapsed = torch.ones(256, 32, dtype=torch.float32)

    iso_loss = loss_fn(isotropic)
    col_loss = loss_fn(collapsed)

    assert iso_loss.dtype == torch.float32
    assert torch.isfinite(iso_loss)
    assert torch.isfinite(col_loss)
    assert float(iso_loss.item()) < 0.05
    assert float(col_loss.item()) > float(iso_loss.item()) * 3.0


def test_sigreg_fp32_gradient_flow_from_fp16_input() -> None:
    torch.manual_seed(7)
    loss_fn = SIGRegLoss(SIGRegConfig(num_projections=64, knots=9))
    latents = torch.randn(32, 16, dtype=torch.float16, requires_grad=True)
    loss = loss_fn(latents)
    assert loss.dtype == torch.float32
    loss.backward()
    assert latents.grad is not None
    assert torch.isfinite(latents.grad).all()


def test_sigreg_diagnostics_keys_and_values() -> None:
    torch.manual_seed(11)
    latents = torch.randn(64, 16)
    diag = compute_latent_isotropy_diagnostics(latents, num_projections=64)
    expected_keys = {
        "sigreg_loss",
        "mean_norm",
        "std_norm",
        "per_dim_std_min",
        "per_dim_std_mean",
        "effective_rank_proxy",
    }
    assert set(diag.keys()) == expected_keys
    assert all(math.isfinite(v) for v in diag.values())
    assert diag["effective_rank_proxy"] > 5.0


def test_checkpoint_provenance_verification(tmp_path: Path) -> None:
    ckpt = tmp_path / "model.pt"
    ckpt.write_bytes(b"onecore-v3-checkpoint-bytes")
    sha = compute_file_sha256(ckpt)

    ok = verify_checkpoint_provenance(ckpt, expected_sha256=sha, global_step=38350)
    assert ok.verified is True
    assert ok.reason == "ok"
    assert ok.global_step == 38350

    bad_sha = verify_checkpoint_provenance(ckpt, expected_sha256="0" * 64)
    assert bad_sha.verified is False
    assert bad_sha.reason == "sha256_mismatch"

    missing = verify_checkpoint_provenance(tmp_path / "missing.pt")
    assert missing.verified is False
    assert missing.reason == "missing_file"


def test_multi_seed_aggregation_and_guarded_selection() -> None:
    agg = aggregate_multi_seed_metrics(
        [
            {"tool_schema_valid": 0.90, "latency_ms": 28.0},
            {"tool_schema_valid": 1.00, "latency_ms": 32.0},
        ]
    )
    assert agg["tool_schema_valid"].mean == pytest.approx(0.95)
    assert agg["tool_schema_valid"].std == pytest.approx(0.05)
    assert agg["latency_ms"].n_seeds == 2

    res = select_guarded_candidate(
        candidates=["bad", "ok_low", "ok_high"],
        scores=[0.99, 0.40, 0.85],
        valid_mask=[False, True, True],
        config=GuardedVerificationConfig(topk=2),
    )
    assert res.selected_candidate == "ok_high"
    assert res.selected_index == 2
    assert res.valid_count == 2
    assert res.topk_indices == [2, 1]


def test_audit_eval_isolation() -> None:
    clean = audit_eval_isolation(["Explain transformers"], ["Solve 2+2"])
    assert clean.isolated is True
    assert clean.overlap_count == 0

    leaked = audit_eval_isolation(["  Solve   2+2  "], ["solve 2+2"])
    assert leaked.isolated is False
    assert leaked.overlap_count == 1
