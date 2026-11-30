from __future__ import annotations

import torch

from onecore.v3.donor_weight_audit import (
    probe_pruned_swiglu,
    select_swiglu_neurons,
    spectral_energy_summary,
    swiglu_forward,
)


def test_swiglu_neuron_selection_has_exact_target_shape_and_is_deterministic():
    generator = torch.Generator().manual_seed(13)
    gate = torch.randn(24, 8, generator=generator)
    up = torch.randn(24, 8, generator=generator)
    down = torch.randn(8, 24, generator=generator)
    keep_a, score_a = select_swiglu_neurons(gate, up, down, 17)
    keep_b, score_b = select_swiglu_neurons(gate, up, down, 17)
    assert keep_a.shape == (17,)
    assert torch.equal(keep_a, keep_b)
    assert torch.equal(score_a, score_b)
    assert keep_a.unique().numel() == 17
    assert keep_a.min() >= 0 and keep_a.max() < 24


def test_pruned_swiglu_reconstruction_is_exact_when_all_neurons_are_kept():
    generator = torch.Generator().manual_seed(19)
    gate = torch.randn(12, 6, generator=generator)
    up = torch.randn(12, 6, generator=generator)
    down = torch.randn(6, 12, generator=generator)
    keep, _ = select_swiglu_neurons(gate, up, down, 12)
    result = probe_pruned_swiglu(gate, up, down, keep, samples=8)
    assert result["relative_output_error"] < 1e-6
    assert result["cosine_similarity"] > 0.999999


def test_pruned_swiglu_has_finite_probe_metrics_and_correct_shape():
    generator = torch.Generator().manual_seed(23)
    gate = torch.randn(32, 10, generator=generator)
    up = torch.randn(32, 10, generator=generator)
    down = torch.randn(10, 32, generator=generator)
    keep, _ = select_swiglu_neurons(gate, up, down, 21)
    result = probe_pruned_swiglu(gate, up, down, keep, samples=12)
    assert all(torch.isfinite(torch.tensor(value)) for value in result.values())
    x = torch.randn(4, 10, generator=generator)
    pruned = swiglu_forward(x, gate[keep], up[keep], down[:, keep])
    assert pruned.shape == (4, 10)


def test_spectral_energy_summary_is_monotone_and_bounded():
    generator = torch.Generator().manual_seed(29)
    matrix = torch.randn(40, 12, generator=generator)
    summary = spectral_energy_summary(matrix)
    assert summary["rank_for_90pct_energy"] <= summary["rank_for_95pct_energy"]
    assert summary["rank_for_95pct_energy"] <= summary["rank_for_99pct_energy"]
    assert 1 <= summary["rank_for_99pct_energy"] <= 12
    assert 0.0 <= summary["top_16_energy_fraction"] <= 1.0


def test_swiglu_importance_rejects_incompatible_shapes():
    gate = torch.randn(16, 8)
    up = torch.randn(16, 8)
    down = torch.randn(7, 16)
    try:
        select_swiglu_neurons(gate, up, down, 10)
    except ValueError as exc:
        assert "down projection" in str(exc)
    else:
        raise AssertionError("incompatible SwiGLU shapes must be rejected")
