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
