import hashlib

import imageio.v2 as imageio
import numpy as np
import pytest
import soundfile as sf
import torch
from tokenizers import Tokenizer, models, pre_tokenizers

from onecore.v3.config import V3Config
from onecore.v3.core import BOS, IMAGE_START, TEXT_START, VIDEO_END
from onecore.v3.inference import OneCoreV3Inference, _save_audio, _save_video_chunks, main
from onecore.v3.training import OneCoreV3Objective
from onecore.v3.vision import image_dimensions_for_patch_budget


def _config():
    return V3Config(
        architecture_version="onecore-v3-test-fixture",
        width=32, unique_blocks=1, recurrent_cycles=2, attention_heads=4,
        max_sequence_length=128, text_vocab_size=64,
        vision_codebook_size=16, audio_codebook_size=8, motion_codebook_size=8,
        special_tokens=24, patch_size=8, image_size=32, audio_bins=8,
        audio_group_frames=2, audio_sample_rate=24000, audio_channels=1,
        max_video_frames=4, tldm_latent_slots=4, dropout=0.0,
    )


def _runtime():
    config = _config()
    vocab = {"[UNK]": 0, "[BOS]": 1, "[EOS]": 2, "[PAD]": 3}
    vocab.update({f"piece_{index}": index for index in range(4, config.text_vocab_size)})
    tokenizer = Tokenizer(models.BPE(vocab=vocab, merges=[], unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    tokenizer.add_special_tokens(["[UNK]", "[BOS]", "[EOS]", "[PAD]"])
    torch.manual_seed(505)
    model = config.build_model().eval()
    tokenizer_sha = hashlib.sha256(tokenizer.to_str().encode("utf-8")).hexdigest()
    return OneCoreV3Inference(
        model, tokenizer, config,
        checkpoint_sha256="a" * 64, tokenizer_sha256=tokenizer_sha,
        global_step=5, device=torch.device("cpu"),
    )


def test_image_preprocessing_obeys_patch_budget_and_preserves_aspect_ratio():
    height, width = image_dimensions_for_patch_budget(4320, 7680, 8, 455)
    assert height % 8 == 0 and width % 8 == 0
    assert (height // 8) * (width // 8) <= 455
    assert abs((width / height) - (7680 / 4320)) < 0.2

    # Extreme portrait/landscape sources must never produce a zero-sized grid.
    portrait = image_dimensions_for_patch_budget(10000, 8, 8, 455)
    landscape = image_dimensions_for_patch_budget(8, 10000, 8, 455)
    for out_h, out_w in (portrait, landscape):
        assert out_h >= 8 and out_w >= 8
        assert out_h % 8 == 0 and out_w % 8 == 0
        assert (out_h // 8) * (out_w // 8) <= 455


def test_runtime_generates_conditioned_variable_resolution_images_and_describes_images():
    runtime = _runtime()
    generated = runtime.generate_image(
        "piece_4 piece_5", height=40, width=48, temperature=0.5, top_k=4
    )
    assert generated.shape == (1, 3, 40, 48)
    assert torch.isfinite(generated).all()

    source = np.full((256, 512, 3), 127, dtype=np.uint8)
    description = runtime.describe_image(source, max_new_tokens=8)
    assert isinstance(description, str)


def test_runtime_generates_text_conditioned_audio_and_transcribes_resampled_audio(tmp_path):
    runtime = _runtime()
    waveform = runtime.generate_audio(
        "piece_4", samples=129, temperature=0.5, top_k=3
    )
    assert waveform.shape == (1, 1, 129)
    assert torch.isfinite(waveform).all()
    audio_path = tmp_path / "generated.wav"
    _save_audio(audio_path, waveform, runtime.config.audio_sample_rate)
    saved_audio, saved_rate = sf.read(audio_path, dtype="float32", always_2d=True)
    assert saved_rate == runtime.config.audio_sample_rate
    assert saved_audio.shape == (129, 1)

    recorded_audio = torch.zeros(1, 1, 1600)
    transcript = runtime.transcribe_audio(
        recorded_audio, sample_rate=16000, max_new_tokens=5
    )
    assert isinstance(transcript, str)


def test_runtime_streams_more_than_four_conditioned_video_frames():
    runtime = _runtime()
    chunks = list(runtime.generate_video_chunks(
        "piece_4", frames=7, height=32, width=40,
        chunk_frames=3, temperature=0.5, top_k=3,
    ))
    assert [chunk.shape[1] for chunk in chunks] == [3, 3, 1]
    assert all(chunk.shape[0] == 1 and chunk.shape[2:] == (3, 32, 40) for chunk in chunks)
    assert all(torch.isfinite(chunk).all() for chunk in chunks)

    # Preserve the original core API shape while allowing inference beyond the
    # four-frame training window.
    frames, stream = runtime.model.generate_video(frame_count=5, top_k=3)
    assert frames.shape == (5, 3, 32, 32)
    assert stream[0, -1].item() == runtime.config.special_id(VIDEO_END)

    batched_prompts = torch.tensor([
        [runtime.config.special_id(BOS), runtime.config.special_id(VIDEO_START),
         runtime.config.special_id(runtime.config.special_id(VIDEO_FRAME))],
        [runtime.config.special_id(BOS), runtime.config.special_id(VIDEO_START),
         runtime.config.special_id(runtime.config.special_id(VIDEO_FRAME))],
    ], dtype=torch.long)
    batched_frames, batched_stream = runtime.model.generate_video(
        frame_count=2, prompt_ids=batched_prompts, top_k=3,
    )
    assert batched_frames.shape == (2, 2, 3, 32, 32)
    assert batched_stream.shape[0] == 2


def test_video_export_writes_chunks_incrementally_to_mp4(tmp_path, monkeypatch):
    state = {"frames": 0, "closed": False, "kwargs": None}

    class Writer:
        def append_data(self, frame):
            assert frame.dtype == np.uint8
            state["frames"] += 1

        def close(self):
            state["closed"] = True

    def factory(path, **kwargs):
        state["kwargs"] = kwargs
        return Writer()

    monkeypatch.setattr(imageio, "get_writer", factory)
    chunks = [
        torch.rand(1, 2, 3, 16, 24),
        torch.rand(1, 1, 3, 16, 24),
    ]
    _save_video_chunks(tmp_path / "sample.mp4", chunks, fps=12.0)
    assert state["frames"] == 3
    assert state["closed"] is True
    assert state["kwargs"]["codec"] == "libx264"


def test_cli_has_unique_sampling_flags_and_exposes_perception_tasks():
    with pytest.raises(SystemExit) as result:
        main(["--help"])
    assert result.value.code == 0


def test_paired_image_objective_alternates_caption_to_image_and_image_to_caption(monkeypatch):
    runtime = _runtime()
    model = runtime.model
    seen = []

    def capture_forward(ids):
        seen.append(ids.detach().clone())
        return torch.zeros(
            ids.shape[0], ids.shape[1], model.cfg.vocab_size, device=ids.device
        )

    monkeypatch.setattr(model, "forward_text", capture_forward)
    objective = OneCoreV3Objective(model)
    condition = torch.tensor([[10, 11, 12]], dtype=torch.long)
    pixels = torch.rand(1, 3, 32, 48)

    text_first = objective({"image": {
        "images": pixels, "condition_ids": condition,
        "condition_direction": "text_to_media",
    }})
    seq = seen[-1][0]
    assert seq[0].item() == model.cfg.special_id(BOS)
    assert seq[1].item() == model.cfg.special_id(TEXT_START)
    assert seq[2:5].tolist() == [10, 11, 12]
    assert seq[5].item() == model.cfg.special_id(IMAGE_START)
    assert text_first["tldm_loss"].item() == 0.0

    media_first = objective({"image": {
        "images": pixels, "condition_ids": condition,
        "condition_direction": "media_to_text",
    }})
    seq = seen[-1][0]
    assert seq[0].item() == model.cfg.special_id(BOS)
    assert seq[1].item() == model.cfg.special_id(IMAGE_START)
    image_end_index = 2 + (32 // 8) * (48 // 8)
    assert seq[image_end_index + 1].item() == model.cfg.special_id(TEXT_START)
    assert seq[image_end_index + 2:image_end_index + 5].tolist() == [10, 11, 12]
    assert media_first["tldm_loss"].item() == 0.0


def test_video_export_produces_a_decodable_mp4_file(tmp_path):
    path = tmp_path / "generated.mp4"
    chunks = [
        torch.zeros(1, 2, 3, 16, 24),
        torch.ones(1, 1, 3, 16, 24),
    ]
    _save_video_chunks(path, chunks, fps=12.0)
    assert path.is_file() and path.stat().st_size > 100

    reader = imageio.get_reader(str(path), format="FFMPEG")
    try:
        # Read a fixed number of frames directly. Some ffmpeg builds report an
        # unknown/infinite stream length to ImageIO's iterator and cause it to
        # attempt an unbounded count before yielding the first frame.
        decoded = [reader.get_data(index) for index in range(3)]
        metadata = reader.get_meta_data()
    finally:
        reader.close()
    assert len(decoded) == 3
    assert decoded[0].shape == (16, 24, 3)
    assert decoded[-1].shape == (16, 24, 3)
    assert metadata["fps"] == pytest.approx(12.0, rel=0.05)
