from __future__ import annotations
import pytest
import torch
from onecore.v3.donor_weight_decomposition import activation_scores, joint_gate_up_svd, metrics, select_neurons, swiglu, weight_scores

def test_joint_gate_up_svd_full_rank_reconstructs_inputs():
    g=torch.randn(24,8,generator=torch.Generator().manual_seed(11))
    u=torch.randn(24,8,generator=torch.Generator().manual_seed(12))
    gr,ur,m=joint_gate_up_svd(g,u,8)
    assert torch.allclose(gr,g,atol=2e-5,rtol=2e-5)
    assert torch.allclose(ur,u,atol=2e-5,rtol=2e-5)
    assert m["retained_spectral_energy"] == pytest.approx(1.0,abs=1e-6)

def test_lower_rank_has_more_error_than_full_rank():
    g=torch.randn(32,12,generator=torch.Generator().manual_seed(13))
    u=torch.randn(32,12,generator=torch.Generator().manual_seed(14))
    _,_,low=joint_gate_up_svd(g,u,4); _,_,full=joint_gate_up_svd(g,u,12)
    assert full["relative_stacked_weight_error"] <= low["relative_stacked_weight_error"]+1e-7
    assert full["retained_spectral_energy"] >= low["retained_spectral_energy"]

def test_activation_and_weight_scores_select_deterministic_target_width():
    gen=torch.Generator().manual_seed(17)
    g=torch.randn(48,16,generator=gen); u=torch.randn(48,16,generator=gen)
    d=torch.randn(16,48,generator=gen); x=torch.randn(64,16,generator=gen)
    ws=weight_scores(g,u,d); ac=activation_scores(g,u,d,x)
    keep=select_neurons(ac,31)
    assert ws.shape==ac.shape==(48,) and torch.isfinite(ws).all() and torch.isfinite(ac).all()
    assert keep.shape==(31,) and keep.unique().numel()==31
    assert torch.equal(keep,select_neurons(ac,31))

def test_coupled_pruning_preserves_tensor_contract():
    gen=torch.Generator().manual_seed(19)
    g=torch.randn(32,10,generator=gen); u=torch.randn(32,10,generator=gen); d=torch.randn(10,32,generator=gen)
    keep=select_neurons(weight_scores(g,u,d),17); x=torch.randn(9,10,generator=gen)
    y=swiglu(x,g[keep],u[keep],d[:,keep])
    assert y.shape==(9,10) and torch.isfinite(y).all()

def test_metrics_are_finite_and_identical_input_is_exact():
    x=torch.randn(5,8,generator=torch.Generator().manual_seed(23))
    same=metrics(x,x.clone())
    assert same["relative_output_error"]==pytest.approx(0.0,abs=1e-7)
    assert same["cosine_similarity"]==pytest.approx(1.0,abs=1e-6)
    assert all(torch.isfinite(torch.tensor(v)) for v in metrics(x,torch.zeros_like(x)).values())

@pytest.mark.parametrize("rank",[0,9,True])
def test_invalid_svd_rank_is_rejected(rank):
    g=torch.randn(12,8); u=torch.randn(12,8)
    with pytest.raises(ValueError): joint_gate_up_svd(g,u,rank)

def test_activation_score_checks_input_width():
    g=torch.randn(12,8); u=torch.randn(12,8); d=torch.randn(8,12)
    with pytest.raises(ValueError,match="calibration inputs"): activation_scores(g,u,d,torch.randn(4,7))


def test_orthogonal_procrustes_recovers_a_heldout_rotation():
    from onecore.v3.donor_weight_decomposition import orthogonal_procrustes
    gen=torch.Generator().manual_seed(31)
    source=torch.randn(1800,32,generator=gen)
    raw=torch.randn(32,32,generator=gen)
    rotation,_=torch.linalg.qr(raw)
    target=source@rotation
    fitted=orthogonal_procrustes(source[:1200],target[:1200])
    cosine=torch.nn.functional.cosine_similarity(source[1200:]@fitted,target[1200:],dim=1)
    assert float(cosine.mean())>0.99999

def test_orthogonal_procrustes_rejects_bad_or_underdetermined_inputs():
    from onecore.v3.donor_weight_decomposition import orthogonal_procrustes
    with pytest.raises(ValueError):
        orthogonal_procrustes(torch.randn(8,12),torch.randn(8,12))
    with pytest.raises(ValueError):
        orthogonal_procrustes(torch.randn(40,12),torch.randn(40,11))

def test_word_pooling_matches_exact_character_spans():
    from onecore.v3.donor_weight_decomposition import _pool_word_vectors
    text="مرحبا بالعالم"
    hidden=torch.tensor([[1.,0.],[3.,0.],[0.,2.],[0.,4.]])
    offsets=[(0,3),(3,5),(6,9),(9,13)]
    pooled=_pool_word_vectors(text,hidden,offsets)
    assert set(pooled)=={(0,5),(6,13)}
    assert torch.allclose(pooled[(0,5)],torch.tensor([2.,0.]))
    assert torch.allclose(pooled[(6,13)],torch.tensor([0.,3.]))


def test_shared_cycle_rotation_recovers_one_transform_for_all_recurrences():
    from onecore.v3.donor_weight_decomposition import fit_shared_cycle_rotation
    gen=torch.Generator().manual_seed(43)
    raw=torch.randn(24,24,generator=gen)
    rotation,_=torch.linalg.qr(raw)
    sources=[torch.randn(700,24,generator=gen) for _ in range(3)]
    targets=[source@rotation for source in sources]
    fitted=fit_shared_cycle_rotation(sources,targets)
    held=torch.randn(400,24,generator=gen)
    cosine=torch.nn.functional.cosine_similarity(held@fitted,held@rotation,dim=1)
    assert float(cosine.mean())>0.99999

def test_shared_cycle_rotation_rejects_mismatched_cycles():
    from onecore.v3.donor_weight_decomposition import fit_shared_cycle_rotation
    with pytest.raises(ValueError):
        fit_shared_cycle_rotation([torch.randn(100,8)],[torch.randn(100,8),torch.randn(100,8)])
    with pytest.raises(ValueError):
        fit_shared_cycle_rotation([torch.randn(100,8)],[torch.randn(100,7)])


def test_ridge_linear_map_recovers_known_transform_on_heldout_rows():
    from onecore.v3.donor_weight_decomposition import ridge_linear_map
    gen=torch.Generator().manual_seed(53)
    source=torch.randn(1800,12,generator=gen)
    truth=torch.randn(12,9,generator=gen)*0.1
    target=source@truth
    mapping,fit=ridge_linear_map(source[:1200],target[:1200],ridge_ratio=1e-7)
    prediction=source[1200:]@mapping
    error=(prediction-target[1200:]).norm()/target[1200:].norm()
    assert float(error)<1e-4
    assert fit["samples"]==1200 and fit["source_width"]==12 and fit["target_width"]==9

def test_ridge_linear_map_rejects_bad_shapes_nonfinite_and_invalid_ridge():
    from onecore.v3.donor_weight_decomposition import ridge_linear_map
    with pytest.raises(ValueError):
        ridge_linear_map(torch.randn(10,4),torch.randn(9,4))
    with pytest.raises(ValueError):
        ridge_linear_map(torch.randn(10,4),torch.full((10,4),float("nan")))
    with pytest.raises(ValueError):
        ridge_linear_map(torch.randn(10,4),torch.randn(10,4),ridge_ratio=0)

def test_coordinate_transformed_swiglu_weights_preserve_expected_shapes_and_mapping():
    from onecore.v3.donor_weight_decomposition import ridge_linear_map, transform_swiglu_weights, swiglu
    gen=torch.Generator().manual_seed(59)
    width,hidden=10,17
    donor_gate=torch.randn(hidden,width,generator=gen)
    donor_up=torch.randn(hidden,width,generator=gen)
    donor_down=torch.randn(width,hidden,generator=gen)
    raw=torch.randn(width,width,generator=gen)
    input_rotation,_=torch.linalg.qr(raw)
    raw_out=torch.randn(width,width,generator=gen)
    output_rotation,_=torch.linalg.qr(raw_out)
    mapped=transform_swiglu_weights(donor_gate,donor_up,donor_down,input_rotation,output_rotation)
    x=torch.randn(8,width,generator=gen)
    # x @ input_rotation equals the donor input; output rotation maps back to target coordinates.
    expected=swiglu(x@input_rotation,donor_gate,donor_up,donor_down)@output_rotation
    actual=swiglu(x,*mapped)
    assert torch.allclose(actual,expected,atol=2e-5,rtol=2e-5)
    assert mapped[0].shape==(hidden,width) and mapped[1].shape==(hidden,width)
    assert mapped[2].shape==(width,hidden)
