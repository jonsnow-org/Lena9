"""The whole SFT round on a tiny model: two rounds, the second resuming the first (main() had no test and ended in a NameError)."""
import json
import sys
from pathlib import Path

import torch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "src"))

import run_v3_sft_kaggle as sft  # noqa: E402


def test_round_runs_to_its_report_and_moves_on_when_nothing_improves(tmp_path, monkeypatch):
    from tokenizers import Tokenizer, models, pre_tokenizers, trainers
    config = sft.OneCoreV3Config(architecture_version="onecore-v3-test-fixture", width=32, unique_blocks=1, recurrent_cycles=1,
                                 attention_heads=4, text_vocab_size=400, vision_codebook_size=8, audio_codebook_size=8,
                                 motion_codebook_size=8, tldm_latent_slots=2)
    tok = Tokenizer(models.BPE(unk_token="<unk>"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    tok.train_from_iterator([(HERE / "sft_dataset_ar_en_tools.jsonl").read_text(encoding="utf-8")],
                            trainers.BpeTrainer(vocab_size=300, special_tokens=["<unk>"]))
    tok_path = tmp_path / "tok.json"
    tok.save(str(tok_path))
    start = tmp_path / "start.pt"
    torch.save({"global_step": 60000, "config": config.to_dict(), "model_state_dict": sft.OneCoreV3Model(config).state_dict()}, start)

    seeds = []
    pairs = [(f"question {i}", f"answer {i}") for i in range(30)]
    monkeypatch.setattr(sft, "collect_hf_pairs", lambda **kw: (seeds.append(kw["seed"]) or (pairs, {})))
    monkeypatch.setattr(sft, "compute_val_loss", lambda *a: 1.0)      # no step ever beats the start

    def run(checkpoint, out):
        monkeypatch.setattr(sys, "argv", ["sft", "--checkpoint", str(checkpoint), "--tokenizer", str(tok_path),
                                          "--output-ckpt", str(out), "--best-ckpt", str(tmp_path / "best.pt"),
                                          "--output-report", str(tmp_path / "report.json"), "--epochs", "1",
                                          "--local-repeat", "1", "--max-runtime-hours", "0", "--grad-accum", "1"])
        sft.main()
        return torch.load(out, weights_only=False)

    first = run(start, tmp_path / "one.pt")
    second = run(tmp_path / "one.pt", tmp_path / "two.pt")
    assert (first["sft_rounds_without_gain"], second["sft_rounds_without_gain"]) == (1, 2)
    assert seeds[1] != seeds[0]
    assert json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))["status"] == "completed"
