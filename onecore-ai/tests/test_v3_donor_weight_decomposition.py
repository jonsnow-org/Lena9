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


def test_ridge_ratio_selection_uses_only_explicit_selection_errors():
    from onecore.v3.donor_weight_decomposition import select_best_ridge_ratio
    # A different held-out score is intentionally not accepted as an argument.
    assert select_best_ridge_ratio({1e-5: 0.31, 1e-4: 0.20, 1e-3: 0.12, 1e-2: 0.18}) == 1e-3

def test_ridge_ratio_selection_rejects_empty_invalid_and_nonfinite_values():
    from onecore.v3.donor_weight_decomposition import select_best_ridge_ratio
    with pytest.raises(ValueError):
        select_best_ridge_ratio({})
    with pytest.raises(ValueError):
        select_best_ridge_ratio({0.0: 0.2})
    with pytest.raises(ValueError):
        select_best_ridge_ratio({1e-3: float("nan")})
    with pytest.raises(ValueError):
        select_best_ridge_ratio({1e-3: -0.1})

def test_ridge_map_sweep_keeps_fit_selection_and_final_heldout_disjoint():
    from onecore.v3.donor_weight_decomposition import (
        _fit_shared_linear_weight_maps, swiglu,
    )
    gen=torch.Generator().manual_seed(67)
    width, hidden, docs_n = 8, 12, 3
    layers=(3,10,17,24)
    donor_inputs=[{} for _ in range(docs_n)]
    donor_outputs=[{} for _ in range(docs_n)]
    one_inputs=[{} for _ in range(docs_n)]
    one_outputs=[{} for _ in range(docs_n)]
    pruned={}
    for layer,block in zip(layers,range(4)):
        gate=torch.randn(hidden,width,generator=gen)*0.1
        up=torch.randn(hidden,width,generator=gen)*0.1
        down=torch.randn(width,hidden,generator=gen)*0.1
        pruned[layer]=(gate,up,down)
        raw_in=torch.randn(width,width,generator=gen)
        c,_=torch.linalg.qr(raw_in)
        raw_out=torch.randn(width,width,generator=gen)
        b,_=torch.linalg.qr(raw_out)
        for doc_index,n_spans in enumerate((300,150,150)):
            donor_inputs[doc_index][layer]={}
            donor_outputs[doc_index][layer]={}
            for cycle in range(3):
                one_inputs[doc_index].setdefault(block,{})[cycle]={}
                one_outputs[doc_index].setdefault(block,{})[cycle]={}
            for token in range(n_spans):
                span=(doc_index,token)
                x_donor=torch.randn(width,generator=gen)
                y_donor=swiglu(x_donor.unsqueeze(0),gate,up,down).squeeze(0)
                donor_inputs[doc_index][layer][span]=x_donor
                donor_outputs[doc_index][layer][span]=y_donor
                x_one=x_donor @ c.T
                y_one=y_donor @ b
                for cycle in range(3):
                    one_inputs[doc_index][block][cycle][span]=x_one + torch.randn(width,generator=gen)*1e-4
                    one_outputs[doc_index][block][cycle][span]=y_one + torch.randn(width,generator=gen)*1e-4
    report,candidates=_fit_shared_linear_weight_maps(
        donor_inputs,donor_outputs,one_inputs,one_outputs,pruned,
        map_fit_documents=1,selection_documents=1,ridge_ratios=(1e-5,1e-3,1e-1),
    )
    assert report["map_fit_documents"]==1
    assert report["hyperparameter_selection_documents"]==1
    assert report["final_heldout_documents"]==1
    assert report["final_heldout_documents_used_for_fit_or_selection"] is False
    assert tuple(sorted(candidates))==(1e-5,1e-3,1e-1)
    assert all(set(candidates[r])==set(range(4)) for r in candidates)
    assert all(len(block["ridge_candidates"])==3 for block in report["blocks"])
    assert all(block["map_fit_word_spans"]==900 for block in report["blocks"])
    assert all(block["selection_word_spans"]==450 for block in report["blocks"])


def test_probe_manifest_hash_is_deterministic_and_content_bound():
    from onecore.v3.donor_weight_decomposition import _probe_manifest_sha256
    docs=["عينة عربية أولى","عينة عربية ثانية"]
    digest=_probe_manifest_sha256(docs)
    assert digest==_probe_manifest_sha256(list(docs))
    assert digest!=_probe_manifest_sha256(list(reversed(docs)))
    assert digest!=_probe_manifest_sha256(["عينة عربية أولى","نص مختلف"])
    with pytest.raises(ValueError):
        _probe_manifest_sha256([])


def test_all_runtime_pipeline_helpers_are_importable():
    from onecore.v3 import donor_weight_decomposition as module
    required = (
        "_probe_manifest_sha256",
        "_probe_documents",
        "_study_layer",
        "_capture_donor_word_inputs",
        "_capture_onecore_word_inputs",
        "_fit_shared_linear_weight_maps",
        "_evaluate_candidate_mlp_tokenwise",
        "run_decomposition",
    )
    assert all(callable(getattr(module, name, None)) for name in required)


def test_general_invertible_coordinate_conjugacy_preserves_swiglu_function():
    from onecore.v3.donor_weight_decomposition import transform_swiglu_weights, swiglu
    gen=torch.Generator().manual_seed(73)
    width, hidden = 11, 19
    gate=torch.randn(hidden,width,generator=gen)
    up=torch.randn(hidden,width,generator=gen)
    down=torch.randn(width,hidden,generator=gen)
    coordinate=torch.eye(width)+0.08*torch.randn(width,width,generator=gen)
    inverse=torch.linalg.inv(coordinate)
    mapped=transform_swiglu_weights(gate,up,down,coordinate,inverse)
    x=torch.randn(23,width,generator=gen)
    expected=swiglu(x@coordinate,gate,up,down)@inverse
    actual=swiglu(x,*mapped)
    assert torch.allclose(actual,expected,atol=3e-5,rtol=3e-5)


def test_shared_conjugate_map_fits_one_map_for_three_cycles_without_final_heldout_leakage():
    from onecore.v3.donor_weight_decomposition import _fit_shared_conjugate_maps
    gen=torch.Generator().manual_seed(79)
    width,hidden,docs_n=8,12,3
    layers=(3,10,17,24)
    donor_inputs=[{} for _ in range(docs_n)]
    one_inputs=[{} for _ in range(docs_n)]
    pruned={}
    coordinate=torch.eye(width)+0.04*torch.randn(width,width,generator=gen)
    for layer,block in zip(layers,range(4)):
        gate=torch.randn(hidden,width,generator=gen)*0.05
        up=torch.randn(hidden,width,generator=gen)*0.05
        down=torch.randn(width,hidden,generator=gen)*0.05
        pruned[layer]=(gate,up,down)
        for doc_index,n_spans in enumerate((300,150,150)):
            donor_inputs[doc_index][layer]={}
            for cycle in range(3):
                one_inputs[doc_index].setdefault(block,{})[cycle]={}
            for token in range(n_spans):
                span=(doc_index,token)
                x_one=torch.randn(width,generator=gen)
                x_donor=x_one@coordinate
                donor_inputs[doc_index][layer][span]=x_donor
                for cycle in range(3):
                    one_inputs[doc_index][block][cycle][span]=x_one+torch.randn(width,generator=gen)*1e-5
    report,candidates,inverses=_fit_shared_conjugate_maps(
        donor_inputs,one_inputs,pruned,map_fit_documents=1,selection_documents=1,
        ridge_ratios=(1e-5,1e-3,1e-1),
    )
    assert report["method"].startswith("shared_residual_coordinate_conjugacy")
    assert report["one_shared_map_per_unique_block_across_all_three_recurrent_cycles"] is True
    assert report["output_map_is_exact_inverse_of_input_map"] is True
    assert report["final_heldout_documents_used_for_fit_or_selection"] is False
    assert tuple(sorted(candidates))==(1e-5,1e-3,1e-1)
    assert set(inverses)==set(candidates)
    for ratio in candidates:
        assert set(candidates[ratio])==set(range(4))
        assert set(inverses[ratio])==set(range(4))
        for block in range(4):
            assert candidates[ratio][block][0].shape==(hidden,width)
            assert torch.isfinite(inverses[ratio][block]).all()


def test_conjugate_map_reports_all_singular_candidates_without_fatal_pipeline_abort():
    from onecore.v3.donor_weight_decomposition import _fit_shared_conjugate_maps
    gen=torch.Generator().manual_seed(83)
    width,hidden,docs_n=8,12,3
    layers=(3,10,17,24)
    donor_inputs=[{} for _ in range(docs_n)]
    one_inputs=[{} for _ in range(docs_n)]
    pruned={}
    coordinate=torch.diag(torch.tensor([1.,1.,1.,1.,1.,1.,1.,1e-12]))
    for layer,block in zip(layers,range(4)):
        gate=torch.randn(hidden,width,generator=gen)*0.05
        up=torch.randn(hidden,width,generator=gen)*0.05
        down=torch.randn(width,hidden,generator=gen)*0.05
        pruned[layer]=(gate,up,down)
        for doc_index,n_spans in enumerate((300,150,150)):
            donor_inputs[doc_index][layer]={}
            for cycle in range(3):
                one_inputs[doc_index].setdefault(block,{})[cycle]={}
            for token in range(n_spans):
                span=(doc_index,token)
                x_one=torch.randn(width,generator=gen)
                donor_inputs[doc_index][layer][span]=x_one@coordinate
                for cycle in range(3):
                    one_inputs[doc_index][block][cycle][span]=x_one
    report,candidates,inverses=_fit_shared_conjugate_maps(
        donor_inputs,one_inputs,pruned,map_fit_documents=1,selection_documents=1,
        ridge_ratios=(1e-12,1e-1),
    )
    assert report["status"]=="no_invertible_candidate_for_all_blocks"
    assert report["ridge_ratios_valid_for_all_blocks"]==[]
    assert candidates=={} and inverses=={}
    assert all(
        row["candidate_valid"] is False
        for block in report["blocks"] for row in block["ridge_candidates"]
    )
    assert all(
        row["invalid_reason"] in {
            "minimum_singular_value_below_1e-10",
            "condition_number_above_1e10",
            "inverse_residual_above_1e-3",
        }
        for block in report["blocks"] for row in block["ridge_candidates"]
    )


def test_apply_donor_mlp_weights_in_memory_copies_exact_shapes_without_changing_parameters():
    from onecore.v3.config import V3Config
    from onecore.v3.donor_weight_decomposition import apply_donor_mlp_weights_in_memory

    cfg = V3Config(
        architecture_version="onecore-v3-test-fixture",
        width=12, unique_blocks=4, recurrent_cycles=3, attention_heads=3,
        max_sequence_length=16, text_vocab_size=64,
        vision_codebook_size=4, audio_codebook_size=4, motion_codebook_size=4,
        special_tokens=8, patch_size=2, image_size=4, audio_bins=4,
        audio_group_frames=2, audio_sample_rate=24000, audio_channels=1,
        max_video_frames=4, tldm_latent_slots=2, dropout=0.0,
    )
    model = cfg.build_model()
    before = model.count_parameters()
    candidates = {}
    for block in range(cfg.unique_blocks):
        gen = torch.Generator().manual_seed(100 + block)
        candidates[block] = (
            torch.randn(cfg.hidden_size, cfg.width, generator=gen),
            torch.randn(cfg.hidden_size, cfg.width, generator=gen),
            torch.randn(cfg.width, cfg.hidden_size, generator=gen),
        )
    report = apply_donor_mlp_weights_in_memory(model, candidates)
    assert model.count_parameters() == before == report["parameters_before"] == report["parameters_after"]
    assert report["parameter_count_unchanged"] is True
    assert report["weights_persisted"] is False
    assert report["checkpoint_written"] is False
    for block, values in candidates.items():
        module = model.blocks[block].mlp
        assert torch.equal(module.gate.weight, values[0])
        assert torch.equal(module.up.weight, values[1])
        assert torch.equal(module.down.weight, values[2])


def test_apply_donor_mlp_weights_in_memory_rejects_incomplete_or_nonfinite_candidates():
    from onecore.v3.config import V3Config
    from onecore.v3.donor_weight_decomposition import apply_donor_mlp_weights_in_memory

    cfg = V3Config(
        architecture_version="onecore-v3-test-fixture",
        width=12, unique_blocks=4, recurrent_cycles=3, attention_heads=3,
        max_sequence_length=16, text_vocab_size=64,
        vision_codebook_size=4, audio_codebook_size=4, motion_codebook_size=4,
        special_tokens=8, patch_size=2, image_size=4, audio_bins=4,
        audio_group_frames=2, audio_sample_rate=24000, audio_channels=1,
        max_video_frames=4, tldm_latent_slots=2, dropout=0.0,
    )
    model = cfg.build_model()
    valid = {
        block: (
            torch.zeros(cfg.hidden_size, cfg.width),
            torch.zeros(cfg.hidden_size, cfg.width),
            torch.zeros(cfg.width, cfg.hidden_size),
        )
        for block in range(cfg.unique_blocks)
    }
    with pytest.raises(ValueError, match="cover every unique"):
        apply_donor_mlp_weights_in_memory(model, {0: valid[0]})
    bad = dict(valid)
    bad[2] = (torch.full((cfg.hidden_size, cfg.width), float("nan")), valid[2][1], valid[2][2])
    with pytest.raises(ValueError, match="invalid shape or values"):
        apply_donor_mlp_weights_in_memory(model, bad)


def test_swiglu_down_projection_scalar_scales_output_exactly():
    from onecore.v3.donor_weight_decomposition import _scale_swiglu_down_projection, swiglu
    gen = torch.Generator().manual_seed(83)
    width, hidden = 9, 15
    weights = (
        torch.randn(hidden, width, generator=gen),
        torch.randn(hidden, width, generator=gen),
        torch.randn(width, hidden, generator=gen),
    )
    x = torch.randn(12, width, generator=gen)
    scale = 0.125
    scaled = _scale_swiglu_down_projection(weights, scale)
    assert torch.allclose(swiglu(x, *scaled), swiglu(x, *weights) * scale, atol=2e-6, rtol=2e-6)
    assert torch.equal(scaled[0], weights[0]) and torch.equal(scaled[1], weights[1])


@pytest.mark.parametrize("scale", [0, -1, float("inf"), float("nan")])
def test_swiglu_down_projection_rejects_invalid_scales(scale):
    from onecore.v3.donor_weight_decomposition import _scale_swiglu_down_projection
    weights = (torch.ones(3, 2), torch.ones(3, 2), torch.ones(2, 3))
    with pytest.raises(ValueError, match="scale"):
        _scale_swiglu_down_projection(weights, scale)

def test_pruned_down_projection_column_ridge_is_guarded_on_disjoint_donor_mlp_reconstruction():
    from onecore.v3.donor_weight_decomposition import fit_pruned_down_projection

    gen = torch.Generator().manual_seed(109)
    width, hidden, target_hidden = 16, 32, 22
    gate = torch.randn(hidden, width, generator=gen) * 0.3
    up = torch.randn(hidden, width, generator=gen) * 0.3
    down = torch.randn(width, hidden, generator=gen) * 0.2
    fit_inputs = torch.randn(240, width, generator=gen)
    selection_inputs = torch.randn(160, width, generator=gen)
    heldout_inputs = torch.randn(180, width, generator=gen)

    report, (kept_gate, kept_up, reconstructed_down) = fit_pruned_down_projection(
        gate, up, down, fit_inputs, selection_inputs, heldout_inputs,
        target_hidden=target_hidden,
        ridge_ratios=(1e-4, 1e-3, 1e-2),
        max_fit_tokens=192,
        max_selection_tokens=128,
        max_iterations=160,
    )
    baseline_error = report["baseline_final_heldout_metrics"]["relative_output_error"]
    selected_error = report["selected_final_heldout_metrics"]["relative_output_error"]
    assert kept_gate.shape == kept_up.shape == (target_hidden, width)
    assert reconstructed_down.shape == (width, target_hidden)
    assert torch.isfinite(reconstructed_down).all()
    assert report["fit_tokens_used"] == 192
    assert report["selection_tokens_used"] == 128
    assert report["final_heldout_tokens"] == heldout_inputs.shape[0]
    assert report["heldout_used_for_fit_or_ridge_selection"] is False
    assert report["weights_persisted"] is False
    assert report["optimizer_updates"] == 0
    assert selected_error <= baseline_error * 1.05 + 1e-8


def test_pruned_down_projection_column_ridge_rejects_invalid_inputs():
    from onecore.v3.donor_weight_decomposition import fit_pruned_down_projection

    gate = torch.randn(24, 8)
    up = torch.randn(24, 8)
    down = torch.randn(8, 24)
    fit_inputs = torch.randn(40, 8)
    selection_inputs = torch.randn(20, 8)
    heldout_inputs = torch.randn(20, 8)
    with pytest.raises(ValueError, match="target hidden width"):
        fit_pruned_down_projection(
            gate, up, down, fit_inputs, selection_inputs, heldout_inputs,
            target_hidden=24,
        )
    with pytest.raises(ValueError, match="finite"):
        fit_pruned_down_projection(
            gate, up, down, torch.full_like(fit_inputs, float("nan")),
            selection_inputs, heldout_inputs, target_hidden=12,
        )

def test_regularized_neuron_scale_solver_recovers_a_known_solution():
    from onecore.v3.donor_weight_decomposition import _solve_regularized_neuron_scales

    gen = torch.Generator().manual_seed(127)
    design = torch.randn(44, 44, generator=gen, dtype=torch.float64)
    gram = design.T @ design
    truth = torch.linspace(0.55, 1.45, 44, dtype=torch.float64)
    ridge = torch.tensor(0.025, dtype=torch.float64)
    rhs = (gram + ridge * torch.eye(44, dtype=torch.float64)) @ truth - ridge
    fitted, iterations, residual = _solve_regularized_neuron_scales(
        gram, rhs, ridge, max_iterations=120, tolerance=1e-10
    )
    assert torch.allclose(fitted, truth, atol=1e-7, rtol=1e-7)
    assert iterations > 0
    assert residual <= 1e-9

def test_candidate_probe_count_includes_the_disjoint_selection_split():
    from onecore.v3.candidate import _candidate_probe_document_counts

    counts = _candidate_probe_document_counts(
        {"documents": 36, "selection_documents": 12},
        {"documents": 48},
    )
    assert counts == {
        "documents_total": 96,
        "calibration_documents": 36,
        "selection_documents": 12,
        "heldout_documents": 48,
    }


def test_failed_candidate_gate_preserves_decomposition_report_without_export(monkeypatch, tmp_path):
    from onecore.v3 import donor_weight_decomposition as module

    def fake_diagnostic(documents, tokenizer_path, seed, weights, include_nll):
        is_candidate = weights is not None
        return {
            "mlp_output_rms_by_block": {str(i): 1.0 for i in range(4)},
            "mlp_outputs_finite": True,
            "finite_logits": True,
            "expected_hook_calls_per_block": 3,
            "mlp_hook_calls_by_block": {str(i): 3 for i in range(4)},
            "mean_next_token_nll": 1.95 if is_candidate else 2.0,
            "heldout_prediction_tokens": 100,
        }

    monkeypatch.setattr(module, "_run_onecore_text_diagnostic", fake_diagnostic)
    tensors = (
        torch.ones(2, 2),
        torch.ones(2, 2),
        torch.ones(2, 2),
    )
    weights = {block: tensors for block in range(4)}
    per_layer = {
        str(block): {
            "accepted_on_selection_split": block != 3,
            "final_heldout_non_degradation_gate_passed": True,
        }
        for block in range(4)
    }
    output = tmp_path / "candidate.pt"
    result = module._evaluate_calibrated_activation_graft(
        ["fit document", "selection document", "heldout document"],
        "unused-tokenizer.json",
        123,
        weights,
        first_document=1,
        selection_documents=1,
        candidate_output=output,
        calibration_metadata=per_layer,
        method="strict-test-fixture",
    )
    assert result["donor_mlp_reconstruction_screen_passed"] is False
    assert result["preliminary_graft_screen_passed"] is False
    assert result["candidate_exported"] is False
    assert "donor_mlp_reconstruction_screen_passed" in result["candidate_export_blocked_reasons"]
    assert "candidate_artifact" not in result
    assert not output.exists()



def test_candidate_serialization_failure_removes_partial_file_and_preserves_report(monkeypatch, tmp_path):
    from onecore.v3 import candidate as candidate_module
    from onecore.v3 import donor_weight_decomposition as module

    def fake_diagnostic(documents, tokenizer_path, seed, weights, include_nll):
        is_candidate = weights is not None
        return {
            "mlp_output_rms_by_block": {str(i): 1.0 for i in range(4)},
            "mlp_outputs_finite": True,
            "finite_logits": True,
            "expected_hook_calls_per_block": 3,
            "mlp_hook_calls_by_block": {str(i): 3 for i in range(4)},
            "mean_next_token_nll": 1.95 if is_candidate else 2.0,
            "heldout_prediction_tokens": 100,
        }

    def fail_after_partial_write(path, **kwargs):
        from pathlib import Path
        Path(path).write_bytes(b"partial-candidate")
        raise RuntimeError("simulated lineage write failure")

    monkeypatch.setattr(module, "_run_onecore_text_diagnostic", fake_diagnostic)
    monkeypatch.setattr(candidate_module, "save_calibrated_mlp_candidate", fail_after_partial_write)
    tokenizer = tmp_path / "tokenizer.json"
    tokenizer.write_text("test-tokenizer", encoding="utf-8")
    output = tmp_path / "candidate.pt"
    tensors = (torch.ones(2, 2), torch.ones(2, 2), torch.ones(2, 2))
    weights = {block: tensors for block in range(4)}
    all_layers_pass = {
        str(block): {
            "accepted_on_selection_split": True,
            "final_heldout_non_degradation_gate_passed": True,
        }
        for block in range(4)
    }
    result = module._evaluate_calibrated_activation_graft(
        ["fit document", "selection document", "heldout document"],
        tokenizer,
        123,
        weights,
        first_document=1,
        selection_documents=1,
        candidate_output=output,
        calibration_metadata=all_layers_pass,
        method="strict-test-fixture",
    )
    assert result["preliminary_graft_screen_passed"] is True
    assert result["candidate_exported"] is False
    assert "simulated lineage write failure" in result["candidate_export_error"]
    assert not output.exists()


def test_probe_documents_uses_the_pinned_fineweb_revision(monkeypatch):
    from types import SimpleNamespace
    import datasets
    import huggingface_hub
    from onecore.v3 import donor_weight_decomposition as module

    calls = {}

    class FakeHfApi:
        def dataset_info(self, repo_id, *, revision=None):
            calls["dataset_info"] = (repo_id, revision)
            return SimpleNamespace(sha=revision)

    rows = [
        {"text": "نص عربي أول للاختبار " * 20},
        {"text": "نص عربي ثان مختلف للاختبار " * 20},
    ]

    def fake_load_dataset(repo_id, **kwargs):
        calls["load_dataset"] = (repo_id, kwargs)
        return iter(rows)

    monkeypatch.setattr(huggingface_hub, "HfApi", FakeHfApi)
    monkeypatch.setattr(datasets, "load_dataset", fake_load_dataset)

    documents, digest, revision = module._probe_documents(2)

    assert len(documents) == 2
    assert digest == module._probe_manifest_sha256(documents)
    assert revision == module.PROBE_REVISION == "af9c13333eb981300149d5ca60a8e9d659b276b9"
    assert calls["dataset_info"] == (module.PROBE_REPO, module.PROBE_REVISION)
    loaded_repo, loaded_kwargs = calls["load_dataset"]
    assert loaded_repo == module.PROBE_REPO
    assert loaded_kwargs["name"] == "arb_Arab"
    assert loaded_kwargs["split"] == "train"
    assert loaded_kwargs["streaming"] is True
    assert loaded_kwargs["revision"] == module.PROBE_REVISION


def test_pruned_down_projection_defaults_use_expanded_fit_and_selection_rows():
    from onecore.v3.donor_weight_decomposition import fit_pruned_down_projection

    gen = torch.Generator().manual_seed(131)
    width, hidden, target_hidden = 8, 20, 12
    gate = torch.randn(hidden, width, generator=gen) * 0.2
    up = torch.randn(hidden, width, generator=gen) * 0.2
    down = torch.randn(width, hidden, generator=gen) * 0.2
    fit_inputs = torch.randn(800, width, generator=gen)
    selection_inputs = torch.randn(400, width, generator=gen)
    heldout_inputs = torch.randn(240, width, generator=gen)

    report, weights = fit_pruned_down_projection(
        gate, up, down, fit_inputs, selection_inputs, heldout_inputs,
        target_hidden=target_hidden,
        ridge_ratios=(1e-4, 1e-2, 1e-1),
        max_iterations=120,
    )

    assert report["fit_tokens_available"] == 800
    assert report["fit_tokens_used"] == 800
    assert report["selection_tokens_available"] == 400
    assert report["selection_tokens_used"] == 400
    assert report["final_heldout_tokens"] == 240
    assert report["heldout_used_for_fit_or_ridge_selection"] is False
    assert report["heldout_used_for_parameter_selection_or_fallback"] is False
    assert all(torch.isfinite(value).all() for value in weights)


def test_final_heldout_inputs_cannot_change_reconstructed_down_projection_or_ridge_choice():
    from onecore.v3.donor_weight_decomposition import fit_pruned_down_projection

    gen = torch.Generator().manual_seed(137)
    width, hidden, target_hidden = 16, 32, 22
    gate = torch.randn(hidden, width, generator=gen) * 0.3
    up = torch.randn(hidden, width, generator=gen) * 0.3
    down = torch.randn(width, hidden, generator=gen) * 0.2
    fit_inputs = torch.randn(240, width, generator=gen)
    selection_inputs = torch.randn(160, width, generator=gen)
    heldout_a = torch.randn(180, width, generator=gen)
    heldout_b = torch.randn(180, width, generator=gen) * 3.0 + 1.5
    kwargs = {
        "target_hidden": target_hidden,
        "ridge_ratios": (1e-4, 1e-3, 1e-2, 1e-1),
        "max_fit_tokens": 192,
        "max_selection_tokens": 128,
        "max_iterations": 160,
    }

    report_a, weights_a = fit_pruned_down_projection(
        gate, up, down, fit_inputs, selection_inputs, heldout_a, **kwargs
    )
    report_b, weights_b = fit_pruned_down_projection(
        gate, up, down, fit_inputs, selection_inputs, heldout_b, **kwargs
    )

    assert report_a["selected_ridge_ratio"] == report_b["selected_ridge_ratio"]
    assert report_a["selected_neuron_indices_sha256"] == report_b["selected_neuron_indices_sha256"]
    assert report_a["selected_selection_metrics"] == report_b["selected_selection_metrics"]
    assert all(torch.equal(a, b) for a, b in zip(weights_a, weights_b))
    assert (
        report_a["baseline_final_heldout_metrics"]["relative_output_error"]
        != report_b["baseline_final_heldout_metrics"]["relative_output_error"]
    )
    assert report_a["heldout_used_for_parameter_selection_or_fallback"] is False
    assert report_b["heldout_used_for_parameter_selection_or_fallback"] is False


def test_candidate_checkpoint_audit_uses_the_donor_decomposition_artifact_name():
    from pathlib import Path

    workflow = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "onecore-ci.yml").read_text(encoding="utf-8")
    producer_name = "name: onecore-v3-donor-decomposition-${{ github.run_id }}"
    consumer_name = 'expected_name = f"onecore-v3-donor-decomposition-{run_id}"'

    assert producer_name in workflow
    assert consumer_name in workflow
