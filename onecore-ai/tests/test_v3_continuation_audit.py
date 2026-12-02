import json
import hashlib

import pytest
import torch
from tokenizers import Tokenizer, models, pre_tokenizers

from onecore.v3.config import V3Config
from onecore.v3.checkpoint import save_v3_checkpoint, sha256_file
from onecore.v3.scheduler import build_v3_scheduler
from onecore.v3.continuation_audit import audit_first_five_update_checkpoint


def _config():
    return V3Config(
        architecture_version="onecore-v3-test-fixture", width=32, unique_blocks=1,
        recurrent_cycles=2, attention_heads=4, max_sequence_length=128, text_vocab_size=64,
        vision_codebook_size=16, audio_codebook_size=8, motion_codebook_size=8,
        special_tokens=24, patch_size=8, image_size=32, audio_bins=8,
        audio_group_frames=2, audio_sample_rate=24000, audio_channels=1,
        max_video_frames=4, tldm_latent_slots=4, dropout=0.0,
    )


def _tokenizer(vocab_size):
    vocab = {"[UNK]": 0}
    vocab.update({f"piece_{index}": index for index in range(1, vocab_size)})
    tokenizer = Tokenizer(models.BPE(vocab=vocab, merges=[], unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    return tokenizer.to_str().encode("utf-8")


def _data_state(manifest_sha):
    families, source_cursors = {}, {}
    for family in ("text", "tool", "image", "audio", "video"):
        source_id = f"fixture-{family}"
        revision = "c" * 40
        families[family] = {"rows_consumed": 5, "last_record_id": f"{family}-row-5"}
        source_cursors[f"{family}::{source_id}@{revision}"] = {
            "family": family, "source_id": source_id, "source_revision": revision,
            "source_url": f"https://example.org/{source_id}", "data_class": "external",
            "split": "train", "rows_consumed": 5,
            "cursor_state": {"mode": "offset", "offset": 5},
            "last_source_row_id_sha256": hashlib.sha256(f"{family}-source-row-5".encode()).hexdigest(),
        }
    return {
        "format_version": 1, "manifest_sha256": manifest_sha, "split": "train",
        "families": families, "source_cursors": source_cursors,
    }


def _save_five_step_training_checkpoint(tmp_path, *, populate_adamw=True):
    config = _config()
    tokenizer_json = _tokenizer(config.text_vocab_size)
    tokenizer_path = tmp_path / "tokenizer.json"
    tokenizer_path.write_bytes(tokenizer_json)
    manifest_sha = "a" * 64
    initial_sha = "b" * 64
    candidate_sha = "c" * 64
    request_sha = "d" * 64
    torch.manual_seed(20261124)
    model = config.build_model()
    optimizer = torch.optim.AdamW(
        model.parameters(), lr=3e-4, betas=(0.9, 0.95), eps=1e-8, weight_decay=0.1
    )
    scheduler = build_v3_scheduler(optimizer, warmup_steps=200, total_steps=20000)
    for _ in range(5):
        if populate_adamw:
            loss = sum(parameter.float().square().mean() for parameter in model.parameters())
            loss.backward()
            optimizer.step()
            optimizer.zero_grad(set_to_none=True)
            scheduler.step()
    donor = {
        "repo_id": "Qwen/Qwen3-0.6B-Base",
        "revision": "da87bfb608c14b7cf20ba1ce41287e8de496c0cd",
        "weight_sha256": "cd2a512003e2f9f3cd3c32a9c3573f820bb28c940f73c57b1ddaa983d9223eba",
        "selected_layers": [3, 10, 17, 24],
        "weight_scope": "SwiGLU gate_proj/up_proj/down_proj only",
    }
    initialization = {
        "kind": "donor_derived_calibrated_mlp",
        "candidate_sha256": candidate_sha,
        "approved_for_training": False,
        "whole_model_quality_certified": False,
        "donor": donor,
    }
    lineage = {
        "run_id": "training-run-5", "session": 2,
        "parent_checkpoint_sha256": initial_sha,
        "initialization": initialization,
        "initialization_seed": 20261124,
        "training_request_sha256": request_sha,
        "initialization_checkpoint_sha256": initial_sha,
        "candidate_weights_sha256": candidate_sha,
        "owner_authorized_initial_updates": 5,
    }
    data_state = _data_state(manifest_sha)
    checkpoint_path = tmp_path / "checkpoint.pt"
    saved = save_v3_checkpoint(
        checkpoint_path, model, optimizer, scheduler, 5, config,
        tokenizer_json=tokenizer_json, manifest_sha256=manifest_sha,
        data_state=data_state, lineage=lineage,
    )
    train_result = {
        "status": "completed_segment",
        "architecture_version": config.architecture_version,
        "config_sha256": config.fingerprint,
        "optimizer": "AdamW",
        "optimizer_betas": [0.9, 0.95],
        "global_step": 5,
        "optimizer_step": 5,
        "segment_start_step": 0,
        "segment_updates": 5,
        "optimizer_updates_total": 5,
        "owner_authorized_initial_updates": 5,
        "initialization_kind": "donor_derived_calibrated_mlp",
        "initialization_checkpoint_sha256": initial_sha,
        "candidate_weights_sha256": candidate_sha,
        "training_request_sha256": request_sha,
        "tokenizer_sha256": hashlib.sha256(tokenizer_json).hexdigest(),
        "manifest_sha256": manifest_sha,
        "train_manifest_sha256": "e" * 64,
        "total_steps": 20000,
        "warmup_steps": 200,
        "learning_rate_base": 3e-4,
        "weight_decay": 0.1,
        "seed": 20261124,
        "quality_certified": False,
        "optimizer_state_entries": len(optimizer.state),
        "checkpoint": saved,
        "lineage": lineage,
        "data_state": data_state,
    }
    result_path = tmp_path / "train_result.json"
    result_path.write_text(json.dumps(train_result), encoding="utf-8")
    return {
        "config": config,
        "checkpoint": checkpoint_path,
        "checkpoint_sha": saved["sha256"],
        "initial_sha": initial_sha,
        "candidate_sha": candidate_sha,
        "request_sha": request_sha,
        "tokenizer_sha": train_result["tokenizer_sha256"],
        "tokenizer_path": tokenizer_path,
        "result_path": result_path,
        "output_path": tmp_path / "continuation-audit.json",
    }


def test_first_five_update_continuation_audit_restores_adamw_schedule_and_all_families(tmp_path):
    fixture = _save_five_step_training_checkpoint(tmp_path)
    report = audit_first_five_update_checkpoint(
        checkpoint_path=fixture["checkpoint"],
        expected_checkpoint_sha256=fixture["checkpoint_sha"],
        expected_initialization_checkpoint_sha256=fixture["initial_sha"],
        expected_candidate_weights_sha256=fixture["candidate_sha"],
        expected_training_request_sha256=fixture["request_sha"],
        expected_tokenizer_sha256=fixture["tokenizer_sha"],
        tokenizer_path=fixture["tokenizer_path"],
        training_result_path=fixture["result_path"],
        output_path=fixture["output_path"],
        config=fixture["config"],
    )
    assert report["status"] == "passed"
    assert report["global_step"] == 5
    assert report["optimizer_updates"] == 5
    assert report["optimizer_state_entries"] > 0
    assert report["adamw_state_step_max"] == 5
    assert report["scheduler_last_epoch"] == 5
    assert set(report["family_cursors"]) == {"text", "tool", "image", "audio", "video"}
    assert all(x["rows_consumed"] >= 5 for x in report["family_cursors"].values())
    assert report["parent_checkpoint_sha256"] == fixture["initial_sha"]
    assert report["candidate_weights_sha256"] == fixture["candidate_sha"]
    assert report["optimizer_step_executed_by_auditor"] is False


def test_first_five_update_continuation_audit_rejects_missing_adamw_state(tmp_path):
    fixture = _save_five_step_training_checkpoint(tmp_path, populate_adamw=False)
    with pytest.raises(ValueError, match="no populated AdamW optimizer state"):
        audit_first_five_update_checkpoint(
            checkpoint_path=fixture["checkpoint"],
            expected_checkpoint_sha256=fixture["checkpoint_sha"],
            expected_initialization_checkpoint_sha256=fixture["initial_sha"],
            expected_candidate_weights_sha256=fixture["candidate_sha"],
            expected_training_request_sha256=fixture["request_sha"],
            expected_tokenizer_sha256=fixture["tokenizer_sha"],
            tokenizer_path=fixture["tokenizer_path"],
            training_result_path=fixture["result_path"],
            output_path=fixture["output_path"],
            config=fixture["config"],
        )


def test_first_five_update_continuation_audit_rejects_fewer_than_five_updates(tmp_path):
    fixture = _save_five_step_training_checkpoint(tmp_path)
    result = json.loads(fixture["result_path"].read_text())
    result["optimizer_updates_total"] = 4
    fixture["result_path"].write_text(json.dumps(result), encoding="utf-8")
    with pytest.raises(ValueError, match="optimizer_updates_total"):
        audit_first_five_update_checkpoint(
            checkpoint_path=fixture["checkpoint"],
            expected_checkpoint_sha256=fixture["checkpoint_sha"],
            expected_initialization_checkpoint_sha256=fixture["initial_sha"],
            expected_candidate_weights_sha256=fixture["candidate_sha"],
            expected_training_request_sha256=fixture["request_sha"],
            expected_tokenizer_sha256=fixture["tokenizer_sha"],
            tokenizer_path=fixture["tokenizer_path"],
            training_result_path=fixture["result_path"],
            output_path=fixture["output_path"],
            config=fixture["config"],
        )
