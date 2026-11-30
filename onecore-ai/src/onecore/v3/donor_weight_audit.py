"""Read-only feasibility audit for grafting donor SwiGLU tensors into OneCore V3.

This module never loads or mutates a OneCore checkpoint and never performs
optimizer updates. Its synthetic Gaussian probes are used only to quantify
the functional error introduced by pruning real donor MLP weights.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import unicodedata
from pathlib import Path
from typing import Any

import torch
import torch.nn.functional as F

DONOR_REPO = "Qwen/Qwen3-0.6B-Base"
DONOR_EXPECTED_WEIGHT_BYTES = 1_192_135_096
DONOR_SELECTED_LAYERS = (3, 10, 17, 24)
TARGET_MLP_WIDTH = 2730


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def swiglu_neuron_scores(gate: torch.Tensor, up: torch.Tensor,
                         down: torch.Tensor) -> torch.Tensor:
    """Rank SwiGLU neurons by coupled input- and output-side weight norms."""
    if gate.ndim != 2 or up.shape != gate.shape or down.ndim != 2:
        raise ValueError("SwiGLU gate/up/down weights must be two-dimensional and shape-compatible")
    if down.shape[0] != gate.shape[1] or down.shape[1] != gate.shape[0]:
        raise ValueError("SwiGLU down projection must be [width, hidden] and match gate/up")
    g = gate.float()
    u = up.float()
    d = down.float()
    scores = (
        torch.linalg.vector_norm(g, dim=1)
        * torch.linalg.vector_norm(u, dim=1)
        * torch.linalg.vector_norm(d, dim=0)
    )
    if not torch.isfinite(scores).all():
        raise ValueError("SwiGLU neuron importance contains non-finite values")
    return scores


def select_swiglu_neurons(gate: torch.Tensor, up: torch.Tensor,
                          down: torch.Tensor, target_hidden: int) -> tuple[torch.Tensor, torch.Tensor]:
    if isinstance(target_hidden, bool) or not isinstance(target_hidden, int):
        raise TypeError("target_hidden must be an integer")
    if not 1 <= target_hidden <= gate.shape[0]:
        raise ValueError("target_hidden must be in [1, donor_hidden]")
    scores = swiglu_neuron_scores(gate, up, down)
    # Stable ranking provides deterministic tie-breaking; sort indices for contiguous tensor views.
    ranked = torch.argsort(scores, descending=True, stable=True)[:target_hidden]
    keep = ranked.sort().values
    return keep, scores


def swiglu_forward(x: torch.Tensor, gate: torch.Tensor, up: torch.Tensor,
                   down: torch.Tensor) -> torch.Tensor:
    return F.linear(F.silu(F.linear(x, gate)) * F.linear(x, up), down)


def probe_pruned_swiglu(gate: torch.Tensor, up: torch.Tensor, down: torch.Tensor,
                        keep: torch.Tensor, *, samples: int = 24,
                        seed: int = 20261201) -> dict[str, float]:
    """Compare full and pruned real-weight MLPs on deterministic synthetic probes."""
    if samples < 2:
        raise ValueError("at least two probe samples are required")
    width = int(gate.shape[1])
    generator = torch.Generator(device="cpu").manual_seed(seed)
    x = torch.randn((samples, width), generator=generator, dtype=torch.float32)
    g, u, d = gate.float(), up.float(), down.float()
    full = swiglu_forward(x, g, u, d)
    pruned = swiglu_forward(x, g[keep], u[keep], d[:, keep])
    reference_norm = torch.linalg.vector_norm(full).clamp_min(1e-12)
    relative_error = torch.linalg.vector_norm(full - pruned) / reference_norm
    cosine = F.cosine_similarity(full.flatten(), pruned.flatten(), dim=0)
    return {
        "synthetic_probe_samples": int(samples),
        "relative_output_error": float(relative_error),
        "cosine_similarity": float(cosine),
        "full_output_rms": float(full.square().mean().sqrt()),
        "pruned_output_rms": float(pruned.square().mean().sqrt()),
    }


def spectral_energy_summary(matrix: torch.Tensor) -> dict[str, Any]:
    """Return exact singular-energy ranks for a bounded real donor weight matrix."""
    if matrix.ndim != 2:
        raise ValueError("SVD input must be a matrix")
    singular = torch.linalg.svdvals(matrix.float())
    energy = singular.square()
    total = energy.sum().clamp_min(1e-20)
    cumulative = torch.cumsum(energy, dim=0) / total
    r90 = int(torch.searchsorted(cumulative, torch.tensor(0.90, dtype=cumulative.dtype)).item()) + 1
    r95 = int(torch.searchsorted(cumulative, torch.tensor(0.95, dtype=cumulative.dtype)).item()) + 1
    r99 = int(torch.searchsorted(cumulative, torch.tensor(0.99, dtype=cumulative.dtype)).item()) + 1
    top_16_fraction = cumulative[min(15, cumulative.numel() - 1)].clamp(min=0.0, max=1.0)
    return {
        "shape": list(matrix.shape),
        "singular_values": int(singular.numel()),
        "rank_for_90pct_energy": r90,
        "rank_for_95pct_energy": r95,
        "rank_for_99pct_energy": r99,
        "top_16_energy_fraction": float(top_16_fraction),
        "smallest_singular_value": float(singular[-1]),
        "largest_singular_value": float(singular[0]),
    }


def _unique_decoded_tokens(tokenizer: Any) -> tuple[dict[str, int], int]:
    vocab = tokenizer.get_vocab()
    special_content = set()
    try:
        serialized = json.loads(tokenizer.to_str())
        special_content = {
            str(item.get("content", ""))
            for item in serialized.get("added_tokens", [])
            if item.get("special", False)
        }
    except Exception:
        special_content = set()
    grouped: dict[str, list[int]] = {}
    for token, token_id in vocab.items():
        if token in special_content:
            continue
        decoded = tokenizer.decode([int(token_id)])
        decoded = unicodedata.normalize("NFC", decoded)
        if not decoded or "\ufffd" in decoded or not decoded.strip():
            continue
        grouped.setdefault(decoded, []).append(int(token_id))
    unique = {text: ids[0] for text, ids in grouped.items() if len(ids) == 1}
    return unique, len(vocab)


def decoded_token_overlap(v3_tokenizer_path: str | Path,
                          donor_tokenizer_path: str | Path) -> dict[str, Any]:
    from tokenizers import Tokenizer
    v3 = Tokenizer.from_file(str(v3_tokenizer_path))
    donor = Tokenizer.from_file(str(donor_tokenizer_path))
    v3_map, v3_vocab = _unique_decoded_tokens(v3)
    donor_map, donor_vocab = _unique_decoded_tokens(donor)
    common = set(v3_map).intersection(donor_map)
    return {
        "v3_vocab_size": int(v3_vocab),
        "donor_vocab_size": int(donor_vocab),
        "v3_unique_decoded_tokens": len(v3_map),
        "donor_unique_decoded_tokens": len(donor_map),
        "exact_decoded_token_overlap": len(common),
        "v3_overlap_fraction_of_unique_tokens": len(common) / max(1, len(v3_map)),
        "donor_overlap_fraction_of_unique_tokens": len(common) / max(1, len(donor_map)),
        "embedding_transfer_rule": "exact unique NFC decoded-string matches only; ambiguous or replacement-character tokens excluded",
    }


def run_audit(v3_tokenizer_path: str | Path, expected_v3_tokenizer_sha256: str) -> dict[str, Any]:
    from huggingface_hub import HfApi, hf_hub_download
    from safetensors import safe_open

    tokenizer_file = Path(v3_tokenizer_path).resolve()
    if not tokenizer_file.is_file():
        raise FileNotFoundError(f"adopted V3 tokenizer not found: {tokenizer_file}")
    actual_v3_sha = sha256_file(tokenizer_file)
    if actual_v3_sha != expected_v3_tokenizer_sha256:
        raise ValueError("V3 tokenizer bytes do not match the adopted immutable artifact")
    from .config import V3Config
    config = V3Config()
    if not config.is_canonical:
        raise ValueError("live OneCore config is not the canonical corrected-spec-3 architecture")

    info = HfApi().model_info(DONOR_REPO, revision="main")
    donor_revision = str(info.sha)
    donor_config_path = hf_hub_download(DONOR_REPO, "config.json", revision=donor_revision)
    donor_tokenizer_path = hf_hub_download(DONOR_REPO, "tokenizer.json", revision=donor_revision)
    donor_weights_path = hf_hub_download(DONOR_REPO, "model.safetensors", revision=donor_revision)
    donor_config = json.loads(Path(donor_config_path).read_text(encoding="utf-8"))
    weight_path = Path(donor_weights_path)
    if weight_path.stat().st_size != DONOR_EXPECTED_WEIGHT_BYTES:
        raise ValueError(
            f"donor weight file size changed: {weight_path.stat().st_size}; "
            f"expected pinned discovery size {DONOR_EXPECTED_WEIGHT_BYTES}"
        )
    donor_weight_sha = sha256_file(weight_path)

    expected_donor = {
        "hidden_size": 1024,
        "num_hidden_layers": 28,
        "num_attention_heads": 16,
        "num_key_value_heads": 8,
        "head_dim": 128,
        "intermediate_size": 3072,
        "vocab_size": 151936,
        "tie_word_embeddings": True,
        "model_type": "qwen3",
    }
    for key, expected in expected_donor.items():
        if donor_config.get(key) != expected:
            raise ValueError(f"Qwen3 config changed for {key}: {donor_config.get(key)!r}, expected {expected!r}")

    torch.set_num_threads(4)
    selected: list[dict[str, Any]] = []
    shape_errors: list[str] = []
    with safe_open(str(weight_path), framework="pt", device="cpu") as archive:
        keys = set(archive.keys())
        embedding_key = "model.embed_tokens.weight"
        if embedding_key not in keys:
            raise ValueError("Qwen3 donor safetensors is missing model.embed_tokens.weight")
        embedding_shape = list(archive.get_slice(embedding_key).get_shape())
        if embedding_shape != [151936, 1024]:
            raise ValueError(f"unexpected Qwen3 embedding shape: {embedding_shape}")

        for layer in range(28):
            prefix = f"model.layers.{layer}.mlp."
            expected_shapes = {
                "gate_proj.weight": [3072, 1024],
                "up_proj.weight": [3072, 1024],
                "down_proj.weight": [1024, 3072],
            }
            for suffix, expected_shape in expected_shapes.items():
                key = prefix + suffix
                if key not in keys:
                    shape_errors.append(f"layer {layer}: missing {key}")
                    continue
                actual_shape = list(archive.get_slice(key).get_shape())
                if actual_shape != expected_shape:
                    shape_errors.append(f"layer {layer}: {key} has shape {actual_shape}, expected {expected_shape}")
        if shape_errors:
            raise ValueError("; ".join(shape_errors[:20]))

        for index, layer in enumerate(DONOR_SELECTED_LAYERS):
            prefix = f"model.layers.{layer}.mlp."
            gate = archive.get_tensor(prefix + "gate_proj.weight").float()
            up = archive.get_tensor(prefix + "up_proj.weight").float()
            down = archive.get_tensor(prefix + "down_proj.weight").float()
            keep, scores = select_swiglu_neurons(gate, up, down, TARGET_MLP_WIDTH)
            retained = scores[keep].sum() / scores.sum().clamp_min(1e-20)
            probe = probe_pruned_swiglu(gate, up, down, keep, seed=20261201 + index)
            combined_in = torch.cat((gate, up), dim=0)
            spectrum = spectral_energy_summary(combined_in)
            selected.append({
                "onecore_unique_block": index,
                "donor_layer": layer,
                "gate_shape": list(gate.shape),
                "up_shape": list(up.shape),
                "down_shape": list(down.shape),
                "target_hidden_width": TARGET_MLP_WIDTH,
                "retained_neurons_fraction": TARGET_MLP_WIDTH / 3072,
                "salience_score_mass_retained": float(retained),
                "pruned_mlp_probe": probe,
                "stacked_gate_up_spectrum": spectrum,
            })
            del gate, up, down, keep, scores, combined_in

    token_overlap = decoded_token_overlap(tokenizer_file, donor_tokenizer_path)
    return {
        "format_version": 1,
        "status": "completed_real_weight_audit",
        "donor": {
            "repo_id": DONOR_REPO,
            "revision": donor_revision,
            "weight_file": "model.safetensors",
            "weight_bytes": int(weight_path.stat().st_size),
            "weight_sha256": donor_weight_sha,
            "license_metadata": "Apache-2.0 model-repository metadata; upstream training-data licensing not audited",
            "architecture": donor_config,
        },
        "onecore": {
            "architecture_version": config.architecture_version,
            "config_sha256": config.fingerprint,
            "trainable_parameters": 86152897,
            "width": config.width,
            "unique_blocks": config.unique_blocks,
            "recurrent_cycles": config.recurrent_cycles,
            "attention_heads": config.attention_heads,
            "target_mlp_hidden_width": TARGET_MLP_WIDTH,
            "text_vocab_size": config.text_vocab_size,
            "unified_vocab_size": config.vocab_size,
            "tokenizer_sha256": actual_v3_sha,
        },
        "embedding": {
            "donor_shape": embedding_shape,
            **token_overlap,
        },
        "compatibility": {
            "hidden_width_match": donor_config["hidden_size"] == config.width,
            "head_dim_match": donor_config["head_dim"] == config.width // config.attention_heads,
            "query_head_mismatch": donor_config["num_attention_heads"] != config.attention_heads,
            "kv_head_mismatch": donor_config["num_key_value_heads"] != config.attention_heads,
            "donor_uses_rope": True,
            "onecore_uses_learned_absolute_positions": True,
            "donor_uses_qk_norm": True,
            "onecore_uses_qk_norm": False,
            "raw_attention_transfer_allowed": False,
            "raw_embedding_id_transfer_allowed": False,
        },
        "selected_mlp_layers": selected,
        "controls": {
            "read_real_donor_safetensors": True,
            "all_28_mlp_tensor_shapes_checked": True,
            "use_donor_logits_or_generated_text": False,
            "use_distillation": False,
            "use_synthetic_training_data": False,
            "synthetic_probes_are_only_for_pruned_weight_function_error": True,
            "optimizer_updates": 0,
            "onecore_checkpoint_loaded_or_written": False,
            "onecore_model_weights_modified": False,
            "tokenizer_or_corpus_modified": False,
        },
        "decision": "not_approved_for_grafting; requires independent held-out OneCore loss evaluation on a trial copy and successful architectural compatibility review",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit real donor weight compatibility without importing weights.")
    parser.add_argument("--v3-tokenizer", required=True)
    parser.add_argument("--v3-tokenizer-sha256", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    output = Path(args.output).resolve()
    report = run_audit(args.v3_tokenizer, args.v3_tokenizer_sha256)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"], "donor_revision": report["donor"]["revision"],
                      "weight_sha256": report["donor"]["weight_sha256"],
                      "v3_token_overlap": report["embedding"]["v3_overlap_fraction_of_unique_tokens"],
                      "selected_layers": len(report["selected_mlp_layers"]),
                      "decision": report["decision"]}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
