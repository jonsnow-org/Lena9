import hashlib

import pytest
from tokenizers import Tokenizer, models, pre_tokenizers

from onecore.v3.checkpoint_audit import audit_checkpoint_round_trip
from onecore.v3.config import V3Config


def _config():
    return V3Config(architecture_version="onecore-v3-test-fixture", width=32, unique_blocks=1,
        recurrent_cycles=2, attention_heads=4, max_sequence_length=128, text_vocab_size=64,
        vision_codebook_size=16, audio_codebook_size=8, motion_codebook_size=8, special_tokens=24,
        patch_size=8, image_size=32, audio_bins=8, audio_group_frames=2, audio_sample_rate=24000,
        audio_channels=1, max_video_frames=4, tldm_latent_slots=4, dropout=0.0)


def _tokenizer_json(vocab_size=64):
    vocab = {"[UNK]": 0, "[BOS]": 1, "[EOS]": 2, "[PAD]": 3}
    vocab.update({f"piece_{index}": index for index in range(4, vocab_size)})
    tokenizer = Tokenizer(models.BPE(vocab=vocab, merges=[], unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    tokenizer.add_special_tokens(["[UNK]", "[BOS]", "[EOS]", "[PAD]"])
    return tokenizer.to_str().encode("utf-8")


def _data_state(manifest_sha):
    families = {}
    source_cursors = {}
    for family in ("text", "tool", "image", "audio", "video"):
        source_id = f"fixture-{family}"
        revision = "c" * 40
        families[family] = {"rows_consumed": 0, "last_record_id": None}
        source_cursors[f"{family}::{source_id}@{revision}"] = {
            "family": family,
            "source_id": source_id,
            "source_revision": revision,
            "source_url": f"https://example.org/{source_id}",
            "data_class": "external",
            "split": "train",
            "rows_consumed": 0,
            "cursor_state": {"mode": "offset", "offset": 0},
            "last_source_row_id_sha256": None,
        }
    return {
        "format_version": 1,
        "manifest_sha256": manifest_sha,
        "split": "train",
        "families": families,
        "source_cursors": source_cursors,
    }


def test_v3_artifact_checkpoint_round_trip_preserves_all_state_without_updates(tmp_path):
    config = _config()
    manifest_sha = "a" * 64
    result = audit_checkpoint_round_trip(
        config=config,
        tokenizer_json=_tokenizer_json(config.text_vocab_size),
        manifest_sha256=manifest_sha,
        data_state=_data_state(manifest_sha),
        output_directory=tmp_path,
        run_id="checkpoint-audit-test",
    )

    assert result["status"] == "passed"
    assert result["global_step"] == 0
    assert result["optimizer_updates"] == 0
    assert result["optimizer_state_entries"] == 0
    assert result["python_numpy_torch_rng_restored"] is True
    assert result["model_optimizer_scheduler_restored"] is True
    assert set(result["family_cursors"]) == {"text", "tool", "image", "audio", "video"}
    assert result["checkpoint_file_retained"] is False
    assert not (tmp_path / "checkpoint-audit-step-000000.pt").exists()


def test_v3_checkpoint_audit_rejects_manifest_state_mismatch(tmp_path):
    config = _config()
    state = _data_state("b" * 64)
    with pytest.raises(ValueError, match="manifest"):
        audit_checkpoint_round_trip(
            config=config,
            tokenizer_json=_tokenizer_json(config.text_vocab_size),
            manifest_sha256="a" * 64,
            data_state=state,
            output_directory=tmp_path,
            run_id="bad-manifest-test",
        )


def test_v3_checkpoint_audit_requires_real_tokenizer_bytes(tmp_path):
    config = _config()
    with pytest.raises(ValueError):
        audit_checkpoint_round_trip(
            config=config,
            tokenizer_json=b"not a tokenizer",
            manifest_sha256="a" * 64,
            data_state=_data_state("a" * 64),
            output_directory=tmp_path,
            run_id="bad-tokenizer-test",
        )


def test_step_zero_checkpoint_uses_the_trainers_shared_lambda_scheduler(tmp_path):
    import torch
    from torch.optim.lr_scheduler import LambdaLR
    from onecore.v3.runner import _learning_rate_multiplier
    from onecore.v3.scheduler import build_v3_scheduler

    parameter = torch.nn.Parameter(torch.ones(()))
    optimizer = torch.optim.AdamW([parameter], lr=3e-4)
    scheduler = build_v3_scheduler(optimizer, warmup_steps=200, total_steps=20000)
    assert isinstance(scheduler, LambdaLR)
    for step in (0, 1, 25, 199, 200, 1000, 10000, 19999, 20000):
        assert scheduler.lr_lambdas[0](step) == pytest.approx(
            _learning_rate_multiplier(step, warmup_steps=200, total_steps=20000),
            rel=0, abs=1e-12,
        )


def test_checkpoint_audit_applies_and_retains_validated_initial_mlp_candidate(tmp_path):
    import torch

    config = _config()
    manifest_sha = "d" * 64
    weights = {
        0: (
            torch.full((config.hidden_size, config.width), 0.25),
            torch.full((config.hidden_size, config.width), 0.5),
            torch.full((config.width, config.hidden_size), 0.75),
        )
    }
    result = audit_checkpoint_round_trip(
        config=config,
        tokenizer_json=_tokenizer_json(config.text_vocab_size),
        manifest_sha256=manifest_sha,
        data_state=_data_state(manifest_sha),
        output_directory=tmp_path,
        run_id="donor-candidate-audit-test",
        initial_mlp_weights=weights,
        initialization_lineage={"kind": "test-fixture", "candidate_sha256": "e" * 64},
        retain_checkpoint=True,
    )
    assert result["status"] == "passed"
    assert result["global_step"] == 0
    assert result["optimizer_updates"] == 0
    assert result["checkpoint_file_retained"] is True
    assert (tmp_path / "checkpoint-audit-step-000000.pt").is_file()
    assert result["initialization_evidence"]["parameter_count_unchanged"] is True
    assert result["parent_lineage"]["initialization"]["kind"] == "test-fixture"


def test_candidate_artifact_round_trip_verifies_file_and_tensor_hashes(tmp_path):
    import torch
    from onecore.v3.candidate import save_calibrated_mlp_candidate, load_calibrated_mlp_candidate

    class FixtureConfig:
        width = 8
        hidden_size = 12
        unique_blocks = 2
        architecture_version = "onecore-v3-test-fixture"
        fingerprint = "f" * 64
        is_canonical = True

    config = FixtureConfig()
    weights = {
        block: (
            torch.full((12, 8), 0.1 + block),
            torch.full((12, 8), 0.2 + block),
            torch.full((8, 12), 0.3 + block),
        ) for block in range(2)
    }
    calibration = {
        "documents": 2,
        "heldout_documents_used_for_scale_fit": False,
        "per_block": {str(i): {"down_projection_scale": 0.1} for i in range(2)},
    }
    heldout = {"documents": 2, "used_for_scale_fit": False}
    evaluation = {
        "preliminary_graft_screen_passed": True,
        "finite_and_bounded_activation_screen_passed": True,
        "five_percent_nll_non_degradation_screen_passed": True,
        "whole_model_quality_gate_passed": False,
    }
    output = tmp_path / "candidate.pt"
    saved = save_calibrated_mlp_candidate(
        output,
        weights=weights,
        config=config,
        tokenizer_sha256="a" * 64,
        donor_repo_id="Qwen/Qwen3-0.6B-Base",
        donor_revision="da87bfb608c14b7cf20ba1ce41287e8de496c0cd",
        donor_weight_sha256="cd2a512003e2f9f3cd3c32a9c3573f820bb28c940f73c57b1ddaa983d9223eba",
        donor_layers=(3, 10, 17, 24),
        probe_repo_id="HuggingFaceFW/fineweb-2",
        probe_config="arb_Arab",
        probe_split="train",
        probe_revision="d" * 40,
        probe_document_set_sha256="e" * 64,
        run_id="candidate-test-run",
        method="test-only",
        calibration=calibration,
        heldout=heldout,
        evaluation=evaluation,
    )
    loaded, metadata = load_calibrated_mlp_candidate(
        output,
        expected_candidate_sha256=saved["sha256"],
        config=config,
        expected_tokenizer_sha256="a" * 64,
    )
    assert metadata["approved_for_training"] is False
    assert metadata["donor"]["revision"] == "da87bfb608c14b7cf20ba1ce41287e8de496c0cd"
    assert torch.equal(loaded[1][2], weights[1][2])

    with pytest.raises(ValueError, match="SHA-256"):
        load_calibrated_mlp_candidate(
            output,
            expected_candidate_sha256="0" * 64,
            config=config,
            expected_tokenizer_sha256="a" * 64,
        )


def test_candidate_artifact_rejects_heldout_calibration_leakage(tmp_path):
    import torch
    from onecore.v3.candidate import save_calibrated_mlp_candidate

    class FixtureConfig:
        width = 8
        hidden_size = 12
        unique_blocks = 1
        architecture_version = "onecore-v3-test-fixture"
        fingerprint = "f" * 64
        is_canonical = True

    with pytest.raises(ValueError, match="held-out documents"):
        save_calibrated_mlp_candidate(
            tmp_path / "bad.pt",
            weights={0: (torch.ones(12, 8), torch.ones(12, 8), torch.ones(8, 12))},
            config=FixtureConfig(),
            tokenizer_sha256="a" * 64,
            donor_repo_id="Qwen/Qwen3-0.6B-Base",
            donor_revision="da87bfb608c14b7cf20ba1ce41287e8de496c0cd",
            donor_weight_sha256="cd2a512003e2f9f3cd3c32a9c3573f820bb28c940f73c57b1ddaa983d9223eba",
            donor_layers=(3, 10, 17, 24),
            probe_repo_id="HuggingFaceFW/fineweb-2",
            probe_config="arb_Arab",
            probe_split="train",
            probe_revision="d" * 40,
            probe_document_set_sha256="e" * 64,
            run_id="candidate-bad-test",
            method="test-only",
            calibration={"documents": 1, "heldout_documents_used_for_scale_fit": True,
                         "per_block": {"0": {"down_projection_scale": 0.1}}},
            heldout={"documents": 1, "used_for_scale_fit": False},
            evaluation={"preliminary_graft_screen_passed": True,
                        "finite_and_bounded_activation_screen_passed": True,
                        "five_percent_nll_non_degradation_screen_passed": True,
                        "whole_model_quality_gate_passed": False},
        )



def test_checkpoint_audit_seeds_model_from_the_canonical_training_request_before_build(tmp_path, monkeypatch):
    import torch

    config = _config()
    observed_seeds = []
    config_type = type(config)
    original_build = config_type.build_model

    def observed_build(self):
        observed_seeds.append(torch.initial_seed())
        return original_build(self)

    # V3Config is a frozen dataclass; patch its class method, not the instance.
    monkeypatch.setattr(config_type, "build_model", observed_build)
    manifest_sha = "f" * 64
    seed = 20261124
    request_sha = "a" * 64
    result = audit_checkpoint_round_trip(
        config=config,
        tokenizer_json=_tokenizer_json(config.text_vocab_size),
        manifest_sha256=manifest_sha,
        data_state=_data_state(manifest_sha),
        output_directory=tmp_path,
        run_id="seeded-candidate-audit-test",
        seed=seed,
        training_request_sha256=request_sha,
    )

    # Both the original and fresh restore model are constructed while the
    # process seed remains the training-request seed; checkpoint loading then
    # restores the saved RNG state after construction.
    assert observed_seeds == [seed, seed]
    assert result["initialization_seed"] == seed
    assert result["training_request_sha256"] == request_sha
    assert result["global_step"] == 0
    assert result["optimizer_updates"] == 0


def test_training_request_seed_loader_validates_and_fingerprints_request(tmp_path):
    import hashlib
    import json
    from onecore.v3.checkpoint_audit import _load_training_request_seed

    request = tmp_path / "v3-training-request.json"
    request.write_text(json.dumps({"seed": 20261124}), encoding="utf-8")
    seed, digest = _load_training_request_seed(request)
    assert seed == 20261124
    assert digest == hashlib.sha256(request.read_bytes()).hexdigest()

    request.write_text(json.dumps({"seed": True}), encoding="utf-8")
    with pytest.raises(ValueError, match="seed"):
        _load_training_request_seed(request)
