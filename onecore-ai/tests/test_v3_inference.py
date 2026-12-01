import hashlib

import pytest
import torch
from tokenizers import Tokenizer, models, pre_tokenizers

from onecore.v3.checkpoint import save_v3_checkpoint
from onecore.v3.config import V3Config
from onecore.v3.inference import OneCoreV3Inference, main
from onecore.v3.core import TOOL_END, TOOL_START, EOS
from onecore.v3.tool_runtime import ToolRuntimeDisabledError


def _config(max_sequence_length=128):
    return V3Config(architecture_version="onecore-v3-test-fixture", width=32, unique_blocks=1,
        recurrent_cycles=2, attention_heads=4, max_sequence_length=max_sequence_length, text_vocab_size=64,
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
        families[family] = {"rows_consumed": 12, "last_record_id": f"{family}-record-12"}
        source_cursors[f"{family}::{source_id}@{revision}"] = {
            "family": family,
            "source_id": source_id,
            "source_revision": revision,
            "source_url": f"https://example.org/{source_id}",
            "data_class": "external",
            "split": "train",
            "rows_consumed": 12,
            "cursor_state": {"mode": "offset", "offset": 12},
            "last_source_row_id_sha256": hashlib.sha256(
                f"{family}-source-row-12".encode()
            ).hexdigest(),
        }
    return {
        "format_version": 1,
        "manifest_sha256": manifest_sha,
        "split": "train",
        "families": families,
        "source_cursors": source_cursors,
    }


def _checkpoint(path, *, max_sequence_length=128):
    config = _config(max_sequence_length=max_sequence_length)
    torch.manual_seed(101)
    model = config.build_model()
    optimizer = torch.optim.AdamW(model.parameters(), lr=1e-3)
    scheduler = torch.optim.lr_scheduler.StepLR(optimizer, step_size=1, gamma=0.8)
    tokenizer_json = _tokenizer_json(config.text_vocab_size)
    manifest_sha = "a" * 64
    saved = save_v3_checkpoint(
        path,
        model,
        optimizer,
        scheduler,
        7,
        config,
        tokenizer_json=tokenizer_json,
        manifest_sha256=manifest_sha,
        data_state=_data_state(manifest_sha),
        lineage={
            "run_id": "v3-inference-test",
            "session": 1,
            "parent_checkpoint_sha256": None,
        },
    )
    return config, saved


def test_v3_inference_loads_hash_pinned_checkpoint_and_generates_text(tmp_path):
    checkpoint = tmp_path / "checkpoint.pt"
    config, saved = _checkpoint(checkpoint)
    runtime = OneCoreV3Inference.from_checkpoint(
        checkpoint,
        expected_checkpoint_sha256=saved["sha256"],
        device="cpu",
    )

    assert runtime.config.fingerprint == config.fingerprint
    assert runtime.global_step == 7
    assert runtime.checkpoint_sha256 == saved["sha256"]
    assert runtime.tokenizer_sha256 == saved["tokenizer_sha256"]
    assert runtime._prompt_ids("Explain the model")[0] == config.special_id(0)
    assert runtime._prompt_ids("Explain the model", append_eos=True)[-1] == config.special_id(1)
    assert not runtime.model.training
    assert all(not parameter.requires_grad for parameter in runtime.model.parameters())

    result = runtime.generate_text(
        "Explain the model",
        max_new_tokens=4,
        temperature=0,
        max_context_tokens=8,
    )
    assert isinstance(result, str)


def test_v3_inference_generates_fixed_image_audio_and_bounded_video(tmp_path):
    checkpoint = tmp_path / "checkpoint.pt"
    _, saved = _checkpoint(checkpoint)
    runtime = OneCoreV3Inference.from_checkpoint(
        checkpoint, expected_checkpoint_sha256=saved["sha256"]
    )
    image = runtime.generate_image()
    audio = runtime.generate_audio(samples=129)
    video = runtime.generate_video(frames=1)
    assert image.shape == (1, 3, 32, 32)
    assert audio.shape == (1, 1, 129)
    assert video.shape == (1, 1, 3, 32, 32)
    assert torch.isfinite(image).all() and torch.isfinite(audio).all() and torch.isfinite(video).all()



def test_v3_inference_rejects_wrong_checkpoint_digest_before_deserialization(tmp_path):
    checkpoint = tmp_path / "checkpoint.pt"
    _checkpoint(checkpoint)
    with pytest.raises(ValueError, match="does not match the trusted artifact digest"):
        OneCoreV3Inference.from_checkpoint(
            checkpoint, expected_checkpoint_sha256="0" * 64
        )


def test_v3_inference_refuses_untrained_checkpoints_by_default(tmp_path):
    checkpoint = tmp_path / "checkpoint.pt"
    config = _config()
    model = config.build_model()
    optimizer = torch.optim.AdamW(model.parameters(), lr=1e-3)
    scheduler = torch.optim.lr_scheduler.StepLR(optimizer, step_size=1, gamma=0.8)
    tokenizer_json = _tokenizer_json(config.text_vocab_size)
    manifest_sha = "a" * 64
    saved = save_v3_checkpoint(
        checkpoint,
        model,
        optimizer,
        scheduler,
        0,
        config,
        tokenizer_json=tokenizer_json,
        manifest_sha256=manifest_sha,
        data_state={
            "format_version": 1,
            "manifest_sha256": manifest_sha,
            "split": "train",
            "families": {
                family: {"rows_consumed": 0, "last_record_id": None}
                for family in ("text", "tool", "image", "audio", "video")
            },
            "source_cursors": {},
        },
        lineage={"run_id": "untrained-fixture", "session": 1, "parent_checkpoint_sha256": None},
    )
    with pytest.raises(ValueError, match="untrained checkpoint"):
        OneCoreV3Inference.from_checkpoint(
            checkpoint, expected_checkpoint_sha256=saved["sha256"]
        )
    runtime = OneCoreV3Inference.from_checkpoint(
        checkpoint,
        expected_checkpoint_sha256=saved["sha256"],
        allow_untrained=True,
    )
    assert runtime.global_step == 0


def test_v3_inference_validates_sampling_arguments(tmp_path):
    checkpoint = tmp_path / "checkpoint.pt"
    _, saved = _checkpoint(checkpoint)
    runtime = OneCoreV3Inference.from_checkpoint(
        checkpoint, expected_checkpoint_sha256=saved["sha256"]
    )
    with pytest.raises(ValueError, match="must not be empty"):
        runtime.generate_text("  ")
    with pytest.raises(ValueError, match="temperature"):
        runtime.generate_text("hello", temperature=-1)


def test_v3_inference_generates_but_does_not_execute_tool_payload(tmp_path, monkeypatch):
    checkpoint = tmp_path / "checkpoint.pt"
    config, saved = _checkpoint(checkpoint)
    runtime = OneCoreV3Inference.from_checkpoint(
        checkpoint, expected_checkpoint_sha256=saved["sha256"]
    )
    expected_payload = '{"name":"calculator","arguments":{"expression":"2+2"}}'
    seen = {}

    class DecodeStub:
        @staticmethod
        def encode(prompt, add_special_tokens=False):
            assert isinstance(prompt, str) and add_special_tokens is False
            return type("Encoding", (), {"ids": [4, 5]})()

        @staticmethod
        def decode(ids, skip_special_tokens=True):
            assert skip_special_tokens is True
            return expected_payload

    def fake_generate(prompt_ids, *, max_new_tokens, temperature, top_k):
        seen["prompt_ids"] = prompt_ids.detach().clone()
        seen["settings"] = (max_new_tokens, temperature, top_k)
        generated = torch.tensor(
            [[5, config.special_id(TOOL_END)]], dtype=torch.long, device=prompt_ids.device
        )
        return torch.cat((prompt_ids, generated), dim=1)

    runtime.tokenizer = DecodeStub()
    monkeypatch.setattr(runtime.model, "generate_tool_payload", fake_generate)
    assert runtime.generate_tool_payload("calculate two plus two") == expected_payload
    assert seen["prompt_ids"][0, -1].item() == config.special_id(TOOL_START)
    assert seen["settings"] == (96, 0.2, 20)
    with pytest.raises(ToolRuntimeDisabledError, match="disabled"):
        runtime.execute_tool_payload(expected_payload)
    assert runtime.execute_tool_payload(expected_payload, enabled=True)["result"] == "4"


def test_v3_inference_rejects_tool_output_without_tool_terminator_or_with_non_text_tokens(
    tmp_path, monkeypatch
):
    checkpoint = tmp_path / "checkpoint.pt"
    config, saved = _checkpoint(checkpoint, max_sequence_length=512)
    runtime = OneCoreV3Inference.from_checkpoint(
        checkpoint, expected_checkpoint_sha256=saved["sha256"]
    )

    def output_with(values):
        def fake_generate(prompt_ids, **kwargs):
            generated = torch.tensor([values], dtype=torch.long, device=prompt_ids.device)
            return torch.cat((prompt_ids, generated), dim=1)
        return fake_generate

    monkeypatch.setattr(
        runtime.model,
        "generate_tool_payload",
        output_with([5, config.special_id(EOS)]),
    )
    with pytest.raises(ValueError, match="EOS instead of TOOL_END"):
        runtime.generate_tool_payload("calculate two plus two")

    monkeypatch.setattr(
        runtime.model,
        "generate_tool_payload",
        output_with([config.vision_start, config.special_id(TOOL_END)]),
    )
    with pytest.raises(ValueError, match="invalid token ID"):
        runtime.generate_tool_payload("calculate two plus two")

    monkeypatch.setattr(
        runtime.model,
        "generate_tool_payload",
        output_with([5, config.special_id(TOOL_END), 6]),
    )
    with pytest.raises(ValueError, match="tokens after or before"):
        runtime.generate_tool_payload("calculate two plus two")


def test_v3_tool_cli_requires_opt_in_before_loading_checkpoint(monkeypatch):
    def unexpected_load(*args, **kwargs):
        pytest.fail("CLI must validate tool opt-in before loading the checkpoint")

    monkeypatch.setattr(OneCoreV3Inference, "from_checkpoint", unexpected_load)
    with pytest.raises(SystemExit) as error:
        main([
            "--checkpoint", "unused.pt",
            "--checkpoint-sha256", "0" * 64,
            "--task", "tool",
            "--prompt", "calculate two plus two",
        ])
    assert error.value.code == 2
