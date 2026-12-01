"""Read-only real-weight decomposition experiment for canonical OneCore V3."""
from __future__ import annotations
import argparse, hashlib, json
from pathlib import Path
from typing import Any
import torch
import torch.nn.functional as F

DONOR_REPO = "Qwen/Qwen3-0.6B-Base"
DONOR_REVISION = "da87bfb608c14b7cf20ba1ce41287e8de496c0cd"
DONOR_BYTES = 1192135096
DONOR_SHA256 = "cd2a512003e2f9f3cd3c32a9c3573f820bb28c940f73c57b1ddaa983d9223eba"
LAYERS = (3, 10, 17, 24)
TARGET_HIDDEN = 2730
PROBE_REPO, PROBE_CONFIG, PROBE_SPLIT = "HuggingFaceFW/fineweb-2", "arb_Arab", "train"
DOCS, MAX_TOKENS, BATCH = 96, 128, 4
SVD_RANKS = (512, 640, 768, 896, 1024)

def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def swiglu(x: torch.Tensor, gate: torch.Tensor, up: torch.Tensor, down: torch.Tensor) -> torch.Tensor:
    return F.linear(F.silu(F.linear(x, gate)) * F.linear(x, up), down)

def weight_scores(gate: torch.Tensor, up: torch.Tensor, down: torch.Tensor) -> torch.Tensor:
    if gate.ndim != 2 or up.shape != gate.shape or down.shape != (gate.shape[1], gate.shape[0]):
        raise ValueError("incompatible SwiGLU gate/up/down shapes")
    return gate.float().norm(dim=1) * up.float().norm(dim=1) * down.float().norm(dim=0)

def activation_scores(gate: torch.Tensor, up: torch.Tensor, down: torch.Tensor, x: torch.Tensor) -> torch.Tensor:
    if x.ndim != 2 or x.shape[1] != gate.shape[1]:
        raise ValueError("calibration inputs must be [tokens, model_width]")
    h = F.silu(F.linear(x.float(), gate.float())) * F.linear(x.float(), up.float())
    scores = h.square().mean(dim=0).sqrt() * down.float().norm(dim=0)
    if not torch.isfinite(scores).all():
        raise ValueError("activation scores are non-finite")
    return scores

def select_neurons(scores: torch.Tensor, count: int) -> torch.Tensor:
    if scores.ndim != 1 or isinstance(count, bool) or not isinstance(count, int):
        raise ValueError("invalid neuron scores or count")
    if not 1 <= count <= scores.numel() or not torch.isfinite(scores).all():
        raise ValueError("neuron count out of range or scores non-finite")
    return torch.argsort(scores, descending=True, stable=True)[:count].sort().values

def metrics(reference: torch.Tensor, candidate: torch.Tensor) -> dict[str, float]:
    a, b = reference.float(), candidate.float()
    error = a.sub(b).norm() / a.norm().clamp_min(1e-12)
    cosine = F.cosine_similarity(a.reshape(-1), b.reshape(-1), dim=0)
    return {
        "relative_output_error": float(error), "cosine_similarity": float(cosine),
        "reference_output_rms": float(a.square().mean().sqrt()),
        "candidate_output_rms": float(b.square().mean().sqrt()),
    }

def joint_gate_up_svd(gate: torch.Tensor, up: torch.Tensor, rank: int):
    if gate.ndim != 2 or up.shape != gate.shape:
        raise ValueError("gate/up must be matching matrices")
    if isinstance(rank, bool) or not isinstance(rank, int) or not 1 <= rank <= gate.shape[1]:
        raise ValueError("SVD rank is outside the input width")
    stacked = torch.cat((gate.float(), up.float()), dim=0)
    left, singular, right = torch.linalg.svd(stacked, full_matrices=False)
    approx = (left[:, :rank] * singular[:rank].unsqueeze(0)) @ right[:rank]
    e = singular.square()
    return approx[:gate.shape[0]], approx[gate.shape[0]:], {
        "rank": rank,
        "retained_spectral_energy": float((e[:rank].sum()/e.sum().clamp_min(1e-20)).clamp(0,1)),
        "relative_stacked_weight_error": float((stacked-approx).norm()/stacked.norm().clamp_min(1e-12)),
    }

def _capture_inputs(model: Any, tokenizer: Any, docs: list[str]) -> dict[int, torch.Tensor]:
    core = getattr(model, "model", model)
    if not hasattr(core, "layers") or len(core.layers) != 28:
        raise ValueError("unexpected Qwen3 layer structure")
    values: dict[int, list[torch.Tensor]] = {i: [] for i in LAYERS}
    mask: dict[str, torch.Tensor | None] = {"v": None}
    handles = []
    def make_hook(layer: int):
        def hook(_module: Any, args: tuple[torch.Tensor, ...]) -> None:
            if not args or not isinstance(args[0], torch.Tensor):
                raise ValueError(f"layer {layer} MLP input missing")
            hidden, valid = args[0].detach().float().cpu(), mask["v"]
            if valid is None or hidden.ndim != 3 or hidden.shape[:2] != valid.shape:
                raise ValueError("MLP activations do not match attention mask")
            for row in range(hidden.shape[0]):
                part = hidden[row][valid[row]]
                if part.numel(): values[layer].append(part.contiguous())
        return hook
    for layer in LAYERS:
        handles.append(core.layers[layer].mlp.register_forward_pre_hook(make_hook(layer)))
    try:
        model.eval()
        with torch.inference_mode():
            for offset in range(0, len(docs), BATCH):
                batch = tokenizer(docs[offset:offset+BATCH], return_tensors="pt",
                                  padding=True, truncation=True, max_length=MAX_TOKENS)
                mask["v"] = batch["attention_mask"].bool().cpu()
                # Hidden activations only; no donor logits, generated text or targets are used.
                model(input_ids=batch["input_ids"], attention_mask=batch["attention_mask"],
                      use_cache=False, return_dict=True)
                mask["v"] = None
    finally:
        for handle in handles: handle.remove()
    if any(not chunks for chunks in values.values()):
        raise RuntimeError("one or more selected donor layers produced no calibration activations")
    return {layer: torch.cat(chunks, dim=0).contiguous() for layer, chunks in values.items()}


def _pool_word_vectors(text: str, hidden: torch.Tensor, offsets: list[tuple[int, int]]) -> dict[tuple[int, int], torch.Tensor]:
    """Pool token states to exact non-whitespace character spans shared by both tokenizers."""
    import re
    if hidden.ndim != 2 or hidden.shape[0] != len(offsets):
        raise ValueError("hidden states and tokenizer offsets must have matching token counts")
    pooled: dict[tuple[int, int], torch.Tensor] = {}
    for match in re.finditer(r"\S+", text):
        start, end = match.span()
        indices = [
            i for i, (left, right) in enumerate(offsets)
            if right > left and left < end and right > start
        ]
        if indices:
            pooled[(start, end)] = hidden[indices].float().mean(dim=0)
    return pooled


def orthogonal_procrustes(source: torch.Tensor, target: torch.Tensor) -> torch.Tensor:
    """Fit a rotation source @ R ~= target; never mutates either input."""
    if source.ndim != 2 or target.shape != source.shape or source.shape[0] < source.shape[1]:
        raise ValueError("Procrustes inputs must be matching [samples, width] matrices with samples >= width")
    if not torch.isfinite(source).all() or not torch.isfinite(target).all():
        raise ValueError("Procrustes inputs must be finite")
    left, _, right = torch.linalg.svd(source.float().T @ target.float(), full_matrices=False)
    return left @ right


def _capture_donor_word_inputs(
    model: Any, tokenizer: Any, documents: list[str]
) -> list[dict[int, dict[tuple[int, int], torch.Tensor]]]:
    """Capture donor MLP input vectors and pool them by source-text word span."""
    result: list[dict[int, dict[tuple[int, int], torch.Tensor]]] = [dict() for _ in documents]
    core = getattr(model, "model", model)
    for start in range(0, len(documents), BATCH):
        doc_ids = list(range(start, min(start + BATCH, len(documents))))
        encoded = [
            tokenizer(
                documents[index], add_special_tokens=False, truncation=True,
                max_length=MAX_TOKENS, return_offsets_mapping=True,
            )
            for index in doc_ids
        ]
        token_ids = [item["input_ids"] for item in encoded]
        offsets = [list(map(tuple, item["offset_mapping"])) for item in encoded]
        lengths = [len(row) for row in token_ids]
        width = max(lengths)
        pad_id = tokenizer.eos_token_id if tokenizer.eos_token_id is not None else 0
        input_ids = torch.full((len(doc_ids), width), int(pad_id), dtype=torch.long)
        attention = torch.zeros((len(doc_ids), width), dtype=torch.long)
        for row, values in enumerate(token_ids):
            input_ids[row, :len(values)] = torch.tensor(values, dtype=torch.long)
            attention[row, :len(values)] = 1

        handles = []
        def hook_for(layer: int):
            def hook(_module: Any, args: tuple[torch.Tensor, ...]) -> None:
                hidden = args[0].detach().float().cpu()
                for row, doc_index in enumerate(doc_ids):
                    length = lengths[row]
                    result[doc_index][layer] = _pool_word_vectors(
                        documents[doc_index], hidden[row, :length], offsets[row]
                    )
            return hook
        for layer in LAYERS:
            handles.append(core.layers[layer].mlp.register_forward_pre_hook(hook_for(layer)))
        try:
            with torch.inference_mode():
                model(input_ids=input_ids, attention_mask=attention, use_cache=False, return_dict=True)
        finally:
            for handle in handles:
                handle.remove()
    return result


def _capture_onecore_word_inputs(
    documents: list[str], tokenizer_path: str | Path, seed: int
) -> list[dict[int, dict[int, dict[tuple[int, int], torch.Tensor]]]]:
    """Capture scratch OneCore MLP inputs for each unique block and recurrent cycle."""
    from tokenizers import Tokenizer
    from .config import V3Config

    cfg = V3Config()
    if not cfg.is_canonical:
        raise ValueError("scratch OneCore basis probe requires canonical corrected-spec-3")
    tokenizer = Tokenizer.from_file(str(tokenizer_path))
    encoded = [tokenizer.encode(text, add_special_tokens=False) for text in documents]
    ids = [item.ids[:MAX_TOKENS] for item in encoded]
    offsets = [list(map(tuple, item.offsets[:MAX_TOKENS])) for item in encoded]
    if any(not row for row in ids):
        raise ValueError("OneCore tokenizer produced an empty probe sequence")

    torch.manual_seed(seed)
    model = cfg.build_model().cpu().eval()
    result: list[dict[int, dict[int, dict[tuple[int, int], torch.Tensor]]]] = [
        dict() for _ in documents
    ]
    for start in range(0, len(documents), BATCH):
        doc_indices = list(range(start, min(start + BATCH, len(documents))))
        lengths = [len(ids[index]) for index in doc_indices]
        width = max(lengths)
        batch = torch.zeros((len(doc_indices), width), dtype=torch.long)
        for row, doc_index in enumerate(doc_indices):
            batch[row, :lengths[row]] = torch.tensor(ids[doc_index], dtype=torch.long)
        calls = {block: 0 for block in range(cfg.unique_blocks)}
        handles = []
        def hook_for(block_index: int):
            def hook(_module: Any, args: tuple[torch.Tensor, ...]) -> None:
                cycle = calls[block_index]
                calls[block_index] += 1
                if cycle >= cfg.recurrent_cycles:
                    raise RuntimeError("OneCore recurrent block called more times than configured")
                hidden = args[0].detach().float().cpu()
                for row, doc_index in enumerate(doc_indices):
                    length = lengths[row]
                    result[doc_index].setdefault(block_index, {})[cycle] = _pool_word_vectors(
                        documents[doc_index], hidden[row, :length], offsets[doc_index]
                    )
            return hook
        for block_index, block in enumerate(model.blocks):
            handles.append(block.mlp.register_forward_pre_hook(hook_for(block_index)))
        try:
            with torch.inference_mode():
                model.forward_hidden(batch, causal=True)
        finally:
            for handle in handles:
                handle.remove()
        if any(calls[index] != cfg.recurrent_cycles for index in calls):
            raise RuntimeError("OneCore did not execute each block in every recurrent cycle")
    del model
    return result


def _basis_alignment_study(
    donor_inputs: list[dict[int, dict[tuple[int, int], torch.Tensor]]],
    onecore_inputs: list[dict[int, dict[int, dict[tuple[int, int], torch.Tensor]]]],
    *, calibration_documents: int,
) -> dict[str, Any]:
    if len(donor_inputs) != len(onecore_inputs) or calibration_documents >= len(donor_inputs):
        raise ValueError("donor/OneCore basis probes or calibration split are inconsistent")
    reports = []
    for layer, block in zip(LAYERS, range(4)):
        for cycle in range(3):
            fit_source, fit_target, held_source, held_target = [], [], [], []
            for doc_index in range(len(donor_inputs)):
                source_map = donor_inputs[doc_index].get(layer, {})
                target_map = onecore_inputs[doc_index].get(block, {}).get(cycle, {})
                spans = sorted(set(source_map).intersection(target_map))
                dest_source = fit_source if doc_index < calibration_documents else held_source
                dest_target = fit_target if doc_index < calibration_documents else held_target
                for span in spans:
                    dest_source.append(source_map[span])
                    dest_target.append(target_map[span])
            if len(fit_source) < 1024 or len(held_source) < 256:
                raise RuntimeError(
                    f"insufficient matched word spans for donor layer {layer}, block {block}, cycle {cycle}: "
                    f"fit={len(fit_source)}, heldout={len(held_source)}"
                )
            x_fit, y_fit = torch.stack(fit_source), torch.stack(fit_target)
            x_test, y_test = torch.stack(held_source), torch.stack(held_target)
            rotation = orthogonal_procrustes(x_fit, y_fit)
            aligned_fit, aligned_test = x_fit @ rotation, x_test @ rotation
            aligned_cos = torch.nn.functional.cosine_similarity(aligned_test, y_test, dim=1)
            reports.append({
                "donor_layer": layer, "onecore_unique_block": block,
                "onecore_recurrent_cycle": cycle,
                "fit_word_spans": int(x_fit.shape[0]), "heldout_word_spans": int(x_test.shape[0]),
                "fit_raw_mean_cosine": float(torch.nn.functional.cosine_similarity(x_fit,y_fit,dim=1).mean()),
                "fit_aligned_mean_cosine": float(torch.nn.functional.cosine_similarity(aligned_fit,y_fit,dim=1).mean()),
                "heldout_raw_mean_cosine": float(torch.nn.functional.cosine_similarity(x_test,y_test,dim=1).mean()),
                "heldout_aligned_mean_cosine": float(aligned_cos.mean()),
                "heldout_aligned_median_cosine": float(aligned_cos.median()),
                "heldout_aligned_p10_cosine": float(torch.quantile(aligned_cos,0.10)),
                "heldout_relative_alignment_error": float(
                    (aligned_test-y_test).norm()/y_test.norm().clamp_min(1e-12)
                ),
                "rotation_sha256": hashlib.sha256(rotation.contiguous().numpy().tobytes()).hexdigest(),
            })
    return {
        "method":"heldout_word_span_orthogonal_procrustes",
        "calibration_documents":calibration_documents,
        "heldout_documents":len(donor_inputs)-calibration_documents,
        "scratch_onecore_seed":20261124,
        "onecore_weights_updated":False,
        "rotation_weights_saved":False,
        "layers":reports,
    }

def _probe_documents(count: int) -> tuple[list[str], str, str]:
    from datasets import load_dataset
    from huggingface_hub import HfApi
    revision = str(HfApi().dataset_info(PROBE_REPO).sha)
    stream = load_dataset(PROBE_REPO, name=PROBE_CONFIG, split=PROBE_SPLIT,
                          streaming=True, revision=revision)
    docs, seen = [], set()
    for row in stream:
        raw = row.get("text")
        if not isinstance(raw, str) or len(raw.strip()) < 200: continue
        value = raw.strip()[:6000]
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        if digest in seen: continue
        seen.add(digest); docs.append(value)
        if len(docs) == count: break
    if len(docs) != count: raise RuntimeError(f"only {len(docs)} unique Arabic docs; expected {count}")
    sample_sha = hashlib.sha256("\n".join(hashlib.sha256(x.encode()).hexdigest() for x in docs).encode()).hexdigest()
    return docs, sample_sha, revision

def _study_layer(layer: int, gate: torch.Tensor, up: torch.Tensor, down: torch.Tensor,
                 calibration: torch.Tensor, heldout: torch.Tensor) -> dict[str, Any]:
    gate, up, down = gate.float(), up.float(), down.float()
    calibration, heldout = calibration.float(), heldout.float()
    reference = swiglu(heldout, gate, up, down)
    ws = weight_scores(gate, up, down)
    acts = activation_scores(gate, up, down, calibration)
    keep_w, keep_a = select_neurons(ws, TARGET_HIDDEN), select_neurons(acts, TARGET_HIDDEN)
    gen = torch.Generator().manual_seed(20261201 + layer)
    keep_r = torch.randperm(gate.shape[0], generator=gen)[:TARGET_HIDDEN].sort().values

    def prune(keep):
        output = swiglu(heldout, gate[keep], up[keep], down[:, keep])
        return metrics(reference, output) | {
            "retained_weight_score_mass": float(ws[keep].sum()/ws.sum().clamp_min(1e-20)),
            "retained_activation_score_mass": float(acts[keep].sum()/acts.sum().clamp_min(1e-20)),
        }

    stacked = torch.cat((gate, up), dim=0)
    left, singular, right = torch.linalg.svd(stacked, full_matrices=False)
    energy = singular.square()
    cumulative = torch.cumsum(energy, 0)/energy.sum().clamp_min(1e-20)
    def rank_for(p):
        return int(torch.searchsorted(cumulative, torch.tensor(p, dtype=cumulative.dtype)).item()) + 1
    spectrum = {
        "matrix_shape": list(stacked.shape), "singular_values": int(singular.numel()),
        "rank_for_90pct_energy": rank_for(.90), "rank_for_95pct_energy": rank_for(.95),
        "rank_for_99pct_energy": rank_for(.99),
        "top_16_energy_fraction": float(cumulative[min(15,cumulative.numel()-1)].clamp(0,1)),
    }
    svd_rows, split = [], gate.shape[0]
    base_norm = stacked.norm().clamp_min(1e-12)
    for rank in SVD_RANKS:
        approx = (left[:,:rank]*singular[:rank].unsqueeze(0)) @ right[:rank]
        g, u = approx[:split], approx[split:]
        candidate = swiglu(heldout, g, u, down)
        item = {
            "rank": rank,
            "retained_spectral_energy": float((energy[:rank].sum()/energy.sum().clamp_min(1e-20)).clamp(0,1)),
            "relative_stacked_weight_error": float((stacked-approx).norm()/base_norm),
        } | metrics(reference,candidate)
        h = F.silu(F.linear(calibration,g))*F.linear(calibration,u)
        score = h.square().mean(0).sqrt()*down.norm(dim=0)
        keep = select_neurons(score,TARGET_HIDDEN)
        item["combined_with_2730_neuron_pruning"] = metrics(reference,swiglu(heldout,g[keep],u[keep],down[:,keep]))
        svd_rows.append(item)

    return {
        "donor_layer": layer, "mapped_unique_block_index": LAYERS.index(layer),
        "calibration_tokens": int(calibration.shape[0]), "heldout_tokens": int(heldout.shape[0]),
        "donor_hidden_width": int(gate.shape[0]), "target_hidden_width": TARGET_HIDDEN,
        "target_shapes": {"gate":[TARGET_HIDDEN,int(gate.shape[1])],
                          "up":[TARGET_HIDDEN,int(up.shape[1])],
                          "down":[int(down.shape[0]),TARGET_HIDDEN]},
        "weight_only_pruning": prune(keep_w),
        "activation_aware_pruning": prune(keep_a),
        "random_pruning_baseline": prune(keep_r),
        "joint_gate_up_svd": {"spectrum":spectrum,"ranks":svd_rows},
        "donor_tensor_sha256": {
            "gate":hashlib.sha256(gate.contiguous().numpy().tobytes()).hexdigest(),
            "up":hashlib.sha256(up.contiguous().numpy().tobytes()).hexdigest(),
            "down":hashlib.sha256(down.contiguous().numpy().tobytes()).hexdigest(),
        },
    }

def run_decomposition(tokenizer_path: str | Path, expected_sha: str) -> dict[str, Any]:
    from huggingface_hub import HfApi, hf_hub_download
    from safetensors import safe_open
    from tokenizers import Tokenizer
    from transformers import AutoModel, AutoTokenizer
    from .config import V3Config

    torch.set_num_threads(4)
    tokenizer_path = Path(tokenizer_path).resolve()
    if not tokenizer_path.is_file() or sha256_file(tokenizer_path) != expected_sha:
        raise ValueError("adopted V3 tokenizer missing or SHA mismatch")
    cfg = V3Config()
    if not cfg.is_canonical or Tokenizer.from_file(str(tokenizer_path)).get_vocab_size()!=cfg.text_vocab_size:
        raise ValueError("OneCore corrected-spec-3 configuration/tokenizer mismatch")
    api = HfApi()
    if str(api.model_info(DONOR_REPO, revision=DONOR_REVISION).sha) != DONOR_REVISION:
        raise ValueError("donor revision no longer matches pinned immutable revision")
    config_path = hf_hub_download(DONOR_REPO,"config.json",revision=DONOR_REVISION)
    weight_path = Path(hf_hub_download(DONOR_REPO,"model.safetensors",revision=DONOR_REVISION))
    if weight_path.stat().st_size!=DONOR_BYTES or sha256_file(weight_path)!=DONOR_SHA256:
        raise ValueError("donor safetensors size or SHA-256 mismatch")
    donor_cfg=json.loads(Path(config_path).read_text())
    expected={"model_type":"qwen3","hidden_size":1024,"num_hidden_layers":28,
              "num_attention_heads":16,"num_key_value_heads":8,"head_dim":128,
              "intermediate_size":3072,"vocab_size":151936,"tie_word_embeddings":True}
    for key,value in expected.items():
        if donor_cfg.get(key)!=value: raise ValueError(f"donor config mismatch: {key}")
    with safe_open(str(weight_path),framework="pt",device="cpu") as f:
        keys=set(f.keys())
        for layer in range(28):
            prefix=f"model.layers.{layer}.mlp."
            for suffix,shape in (("gate_proj.weight",[3072,1024]),("up_proj.weight",[3072,1024]),("down_proj.weight",[1024,3072])):
                name=prefix+suffix
                if name not in keys or list(f.get_slice(name).get_shape())!=shape:
                    raise ValueError(f"unexpected donor tensor shape: {name}")
    docs, sample_sha, data_revision=_probe_documents(DOCS)
    calibration_docs, heldout_docs=docs[:48],docs[48:]
    donor_tokenizer=AutoTokenizer.from_pretrained(DONOR_REPO,revision=DONOR_REVISION,use_fast=True,trust_remote_code=False)
    model=AutoModel.from_pretrained(DONOR_REPO,revision=DONOR_REVISION,torch_dtype=torch.float32,
                                    low_cpu_mem_usage=True,use_safetensors=True,trust_remote_code=False,
                                    attn_implementation="eager").to("cpu")
    cal=_capture_inputs(model,donor_tokenizer,calibration_docs)
    held=_capture_inputs(model,donor_tokenizer,heldout_docs)
    donor_word_inputs=_capture_donor_word_inputs(model,donor_tokenizer,docs)
    training_request=json.loads(Path("onecore-ai/v3-training-request.json").read_text(encoding="utf-8"))
    scratch_seed=int(training_request["seed"])
    onecore_word_inputs=_capture_onecore_word_inputs(docs,tokenizer_path,scratch_seed)
    basis_alignment=_basis_alignment_study(donor_word_inputs,onecore_word_inputs,calibration_documents=48)
    rows=[]
    with safe_open(str(weight_path),framework="pt",device="cpu") as f:
        for layer in LAYERS:
            p=f"model.layers.{layer}."
            rows.append(_study_layer(layer,f.get_tensor(p+"mlp.gate_proj.weight"),
                                     f.get_tensor(p+"mlp.up_proj.weight"),f.get_tensor(p+"mlp.down_proj.weight"),
                                     cal[layer],held[layer]))
    del model
    return {
        "format_version":2,"status":"completed_real_weight_decomposition",
        "donor":{"repo_id":DONOR_REPO,"revision":DONOR_REVISION,"weight_bytes":DONOR_BYTES,"weight_sha256":DONOR_SHA256,
                 "architecture":donor_cfg,"license_metadata":"Apache-2.0 repository metadata; upstream training data licensing not audited"},
        "probe_data":{"repo_id":PROBE_REPO,"config":PROBE_CONFIG,"split":PROBE_SPLIT,"revision":data_revision,
                      "documents":DOCS,"calibration_documents":48,"heldout_documents":48,
                      "max_tokens_per_document":MAX_TOKENS,"ordered_document_hash_sha256":sample_sha,"raw_text_saved":False},
        "onecore_target":{"architecture_version":cfg.architecture_version,"config_sha256":cfg.fingerprint,
                          "trainable_parameters":86152897,"text_vocab_size":32000,"unified_vocab_size":33048,
                          "target_swiglu_width":TARGET_HIDDEN,"tokenizer_sha256":expected_sha},
        "selected_layers":rows,
        "residual_basis_alignment":basis_alignment,
        "compatibility":{"donor_attention_heads":16,"onecore_attention_heads":8,
                         "donor_kv_heads":8,"onecore_kv_heads":8,"donor_uses_rope":True,
                         "onecore_uses_learned_absolute_positions":True,"donor_qk_norm":True,
                         "onecore_qk_norm":False,"raw_attention_transfer_allowed":False,
                         "raw_embedding_id_transfer_allowed":False,"only_swiglu_mlp_studied":True},
        "controls":{"hidden_activations_only":True,"donor_logits_read":False,"generated_text":False,
                    "distillation":False,"synthetic_training_data":False,"onecore_model_instantiated":False,
                    "onecore_checkpoint_loaded_or_written":False,"onecore_weights_modified":False,
                    "optimizer_updates":0,"tokenizer_or_corpus_modified":False,"donor_weights_saved":False,
                    "validation_or_test_rows_used":0},
        "decision":"research_only_not_approved_for_grafting; this measures donor MLP compression, not quality gain in randomly initialized OneCore",
    }

def main(argv=None):
    parser=argparse.ArgumentParser(description="Read-only real-weight OneCore SVD/pruning feasibility study")
    parser.add_argument("--v3-tokenizer",required=True); parser.add_argument("--v3-tokenizer-sha256",required=True)
    parser.add_argument("--output",required=True); args=parser.parse_args(argv)
    report=run_decomposition(args.v3_tokenizer,args.v3_tokenizer_sha256)
    output=Path(args.output).resolve(); output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2,sort_keys=True,allow_nan=False)+"\n",encoding="utf-8")
    print(json.dumps({"status":report["status"],"probe_sha256":report["probe_data"]["ordered_document_hash_sha256"],
                      "layers":[{"layer":r["donor_layer"],"activation_prune_error":r["activation_aware_pruning"]["relative_output_error"],
                                 "weight_prune_error":r["weight_only_pruning"]["relative_output_error"],
                                 "random_prune_error":r["random_pruning_baseline"]["relative_output_error"],
                                 "svd_r99":r["joint_gate_up_svd"]["spectrum"]["rank_for_99pct_energy"]} for r in report["selected_layers"]],
                      "decision":report["decision"]},ensure_ascii=False),flush=True)
    return 0
if __name__=="__main__": raise SystemExit(main())
