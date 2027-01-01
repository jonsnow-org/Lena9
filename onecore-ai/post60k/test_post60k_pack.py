from pathlib import Path
import sys
import torch
import torch.nn as nn

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from quantize_v3_int8_int4 import compress_state_dict, decompress_state_dict
from run_v3_sft_tool_alignment import (
    validate_sft_jsonl,
    build_masked_example,
    response_only_ce_loss,
    save_v3_checkpoint_atomic,
    ARCHITECTURE_VERSION,
)


def test_sft_dataset_covers_all_10_allowed_tools():
    summary = validate_sft_jsonl(HERE / "sft_dataset_ar_en_tools.jsonl")
    assert summary["errors"] == []
    assert summary["missing_tools"] == []
    assert summary["examples"] >= 18
    assert summary["tool_calls"] >= 12


def test_int8_and_int4_real_compression():
    torch.manual_seed(0)
    sd = {
        "embed.weight": torch.randn(1024, 256),
        "proj.weight": torch.randn(512, 256),
        "norm.weight": torch.ones(256),
    }
    q8, r8 = compress_state_dict(sd, mode="int8")
    q4, r4 = compress_state_dict(sd, mode="int4", group_size=64)
    assert r8.quantized_size_mb < r8.fp32_size_mb * 0.35
    assert r4.quantized_size_mb < r4.fp32_size_mb * 0.22
    assert r8.mean_abs_error < 0.02
    assert r4.mean_abs_error < 0.20
    restored = decompress_state_dict(q8)
    assert restored["embed.weight"].shape == sd["embed.weight"].shape


def test_response_only_loss_masking_and_atomic_checkpoint(tmp_path: Path):
    ids, labels = build_masked_example([10, 11, 12], [20, 21, 22])
    assert labels[:3].tolist() == [-100, -100, -100]
    assert labels[3:].tolist() == [20, 21, 22]

    model = nn.Sequential(nn.Embedding(64, 16), nn.Linear(16, 64))
    opt = torch.optim.AdamW(model.parameters(), lr=1e-3)
    logits = model(ids.unsqueeze(0))
    loss = response_only_ce_loss(logits, labels.unsqueeze(0))
    assert torch.isfinite(loss)
    loss.backward()
    opt.step()

    ckpt_path = tmp_path / "onecore_v3_sft_ckpt.pt"
    save_v3_checkpoint_atomic(ckpt_path, model, opt, step=60010, best_loss=float(loss.item()))
    loaded = torch.load(ckpt_path, weights_only=False)
    assert loaded["step"] == 60010
    assert loaded["architecture_version"] == ARCHITECTURE_VERSION
    assert "model_state_dict" in loaded
    assert "optimizer_state_dict" in loaded


def test_sft_examples_carry_the_control_tokens_the_generator_uses():
    ids, labels = build_masked_example([10, 11], [20, 21], bos_id=1000, eos_id=1001)
    assert ids.tolist() == [1000, 10, 11, 20, 21, 1001]
    assert labels.tolist() == [-100, -100, -100, 20, 21, 1001]
    cut, cut_labels = build_masked_example([10, 11], [20, 21], max_seq_len=4, bos_id=1000, eos_id=1001)
    assert cut.tolist() == [1000, 10, 11, 20] and cut_labels.tolist()[-1] == 20


def test_held_out_pairs_stay_held_out_and_are_never_upsampled_into_training():
    from run_v3_sft_kaggle import load_resumed_weights, split_pairs

    hf = [(f"question {i}", f"answer {i}") for i in range(400)]
    local = [(f"tool {i}", f"call {i}") for i in range(100)]
    train, held = split_pairs(hf + hf[:50], local, 5, 1000)
    assert held and not set(held) & set(train)
    assert split_pairs(list(reversed(hf)), local, 5, 1000)[1] == held
    assert train.count(next(p for p in local if p not in held)) == 5
    try:
        load_resumed_weights(nn.Linear(4, 4), {"other.weight": torch.zeros(1)})
    except RuntimeError as exc:
        assert "does not fit" in str(exc)
    else:
        raise AssertionError("a checkpoint that does not fit was accepted")


def test_cpt_checkpoint_helper_matches_the_canonical_writer(tmp_path: Path):
    from run_v3_cpt_kaggle import save_cpt_checkpoint
    from run_v3_sft_kaggle import OneCoreV3Config, OneCoreV3Model

    config = OneCoreV3Config(architecture_version="onecore-v3-test-fixture", width=32,
                             unique_blocks=1, recurrent_cycles=1, attention_heads=4,
                             text_vocab_size=400, vision_codebook_size=8, audio_codebook_size=8,
                             motion_codebook_size=8, tldm_latent_slots=2)
    model = OneCoreV3Model(config)
    optimizer = torch.optim.AdamW(model.parameters(), lr=1e-4)
    target = tmp_path / "cpt.pt"
    save_cpt_checkpoint(model, optimizer, config, target, step=60421, best_val_loss=2.5)
    payload = torch.load(target, weights_only=False)
    assert payload["global_step"] == 60421
    assert payload["step"] == 60421
    assert payload["stage"] == "cpt"
    assert payload["best_val_loss"] == 2.5
    assert payload["config"]["architecture_version"] == "onecore-v3-test-fixture"
    assert "model_state_dict" in payload and "optimizer_state_dict" in payload
