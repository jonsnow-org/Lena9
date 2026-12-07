"""Read-only real-weight decomposition experiment for canonical OneCore V3."""
from __future__ import annotations
import argparse, hashlib, json, math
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
PROBE_REVISION = "af9c13333eb981300149d5ca60a8e9d659b276b9"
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

def _probe_manifest_sha256(documents: list[str]) -> str:
    if not documents or any(not isinstance(value, str) or not value for value in documents):
        raise ValueError("probe documents must be a non-empty list of non-empty strings")
    return hashlib.sha256(
        "\n".join(hashlib.sha256(value.encode("utf-8")).hexdigest() for value in documents).encode("ascii")
    ).hexdigest()


def _probe_documents(count: int) -> tuple[list[str], str, str]:
    from datasets import load_dataset
    from huggingface_hub import HfApi

    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError("probe document count must be a positive integer")
    revision_info = HfApi().dataset_info(PROBE_REPO, revision=PROBE_REVISION)
    revision = str(revision_info.sha)
    if revision != PROBE_REVISION:
        raise RuntimeError("FineWeb-2 probe revision does not match the pinned immutable revision")
    stream = load_dataset(
        PROBE_REPO, name=PROBE_CONFIG, split=PROBE_SPLIT,
        streaming=True, revision=PROBE_REVISION,
    )
    docs, seen = [], set()
    for row in stream:
        raw = row.get("text")
        if not isinstance(raw, str) or len(raw.strip()) < 200:
            continue
        value = raw.strip()[:6000]
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        docs.append(value)
        if len(docs) == count:
            break
    if len(docs) != count:
        raise RuntimeError(f"only {len(docs)} unique Arabic docs; expected {count}")
    return docs, _probe_manifest_sha256(docs), revision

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
    model: Any, tokenizer: Any, documents: list[str],
    pruned_weights: dict[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]],
):
    """Capture donor input/full output plus activation-pruned MLP output by word span."""
    inputs, outputs, pruned_outputs = ([dict() for _ in documents] for _ in range(3))
    core = getattr(model, "model", model)
    for start in range(0, len(documents), BATCH):
        doc_ids = list(range(start, min(start + BATCH, len(documents))))
        encoded = [tokenizer(documents[i], add_special_tokens=False, truncation=True,
                             max_length=MAX_TOKENS, return_offsets_mapping=True) for i in doc_ids]
        ids = [item["input_ids"] for item in encoded]
        offsets = [list(map(tuple, item["offset_mapping"])) for item in encoded]
        lengths = [len(row) for row in ids]
        width = max(lengths)
        pad_id = tokenizer.eos_token_id if tokenizer.eos_token_id is not None else 0
        input_ids = torch.full((len(doc_ids), width), int(pad_id), dtype=torch.long)
        attention = torch.zeros((len(doc_ids), width), dtype=torch.long)
        for row, values in enumerate(ids):
            input_ids[row, :len(values)] = torch.tensor(values, dtype=torch.long)
            attention[row, :len(values)] = 1
        handles = []

        def pre_hook_for(layer: int):
            gate, up, down = pruned_weights[layer]
            def hook(_module: Any, args: tuple[torch.Tensor, ...]) -> None:
                hidden = args[0].detach().float().cpu()
                candidate = swiglu(hidden, gate, up, down)
                for row, doc_index in enumerate(doc_ids):
                    n = lengths[row]
                    inputs[doc_index][layer] = _pool_word_vectors(
                        documents[doc_index], hidden[row, :n], offsets[row])
                    pruned_outputs[doc_index][layer] = _pool_word_vectors(
                        documents[doc_index], candidate[row, :n], offsets[row])
            return hook

        def output_hook_for(layer: int):
            def hook(_module: Any, _args: tuple[torch.Tensor, ...], output: torch.Tensor) -> None:
                if not isinstance(output, torch.Tensor) or output.ndim != 3:
                    raise ValueError(f"Qwen3 layer {layer} MLP output is not a rank-3 tensor")
                hidden = output.detach().float().cpu()
                for row, doc_index in enumerate(doc_ids):
                    n = lengths[row]
                    outputs[doc_index][layer] = _pool_word_vectors(
                        documents[doc_index], hidden[row, :n], offsets[row])
            return hook

        for layer in LAYERS:
            module = core.layers[layer].mlp
            handles.append(module.register_forward_pre_hook(pre_hook_for(layer)))
            handles.append(module.register_forward_hook(output_hook_for(layer)))
        try:
            with torch.inference_mode():
                model(input_ids=input_ids, attention_mask=attention, use_cache=False, return_dict=True)
        finally:
            for handle in handles:
                handle.remove()
    return inputs, outputs, pruned_outputs


def _capture_onecore_word_inputs(documents: list[str], tokenizer_path: str | Path, seed: int):
    """Capture OneCore scratch MLP input/output activations for all 3 recurrences."""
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
    inputs, outputs = [dict() for _ in documents], [dict() for _ in documents]
    for start in range(0, len(documents), BATCH):
        doc_indices = list(range(start, min(start + BATCH, len(documents))))
        lengths = [len(ids[i]) for i in doc_indices]
        batch = torch.zeros((len(doc_indices), max(lengths)), dtype=torch.long)
        for row, doc_index in enumerate(doc_indices):
            batch[row, :lengths[row]] = torch.tensor(ids[doc_index], dtype=torch.long)
        calls, handles = {i: 0 for i in range(cfg.unique_blocks)}, []

        def pre_hook_for(block_index):
            def hook(_module, args):
                cycle = calls[block_index]
                calls[block_index] += 1
                if cycle >= cfg.recurrent_cycles:
                    raise RuntimeError("OneCore recurrent block called too many times")
                hidden = args[0].detach().float().cpu()
                for row, doc_index in enumerate(doc_indices):
                    n = lengths[row]
                    inputs[doc_index].setdefault(block_index, {})[cycle] = _pool_word_vectors(
                        documents[doc_index], hidden[row, :n], offsets[doc_index])
            return hook

        def output_hook_for(block_index):
            def hook(_module, _args, output):
                if not isinstance(output, torch.Tensor) or output.ndim != 3:
                    raise ValueError(f"OneCore block {block_index} MLP output is not rank-3")
                cycle = calls[block_index] - 1
                if not 0 <= cycle < cfg.recurrent_cycles:
                    raise RuntimeError("OneCore output hook observed invalid recurrence index")
                hidden = output.detach().float().cpu()
                for row, doc_index in enumerate(doc_indices):
                    n = lengths[row]
                    outputs[doc_index].setdefault(block_index, {})[cycle] = _pool_word_vectors(
                        documents[doc_index], hidden[row, :n], offsets[doc_index])
            return hook

        for block_index, block in enumerate(model.blocks):
            handles.append(block.mlp.register_forward_pre_hook(pre_hook_for(block_index)))
            handles.append(block.mlp.register_forward_hook(output_hook_for(block_index)))
        try:
            with torch.inference_mode():
                model.forward_hidden(batch, causal=True)
        finally:
            for handle in handles:
                handle.remove()
        if any(calls[i] != cfg.recurrent_cycles for i in calls):
            raise RuntimeError("OneCore failed to call every block in all recurrent cycles")
    del model
    return inputs, outputs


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


def fit_shared_cycle_rotation(source_by_cycle: list[torch.Tensor], target_by_cycle: list[torch.Tensor]) -> torch.Tensor:
    """Fit one orthogonal map jointly across all recurrent cycles."""
    if not source_by_cycle or len(source_by_cycle) != len(target_by_cycle):
        raise ValueError("source and target must have the same non-zero number of cycles")
    for source, target in zip(source_by_cycle, target_by_cycle):
        if source.ndim != 2 or target.shape != source.shape:
            raise ValueError("each source/target cycle must be a matching rank-2 matrix")
    return orthogonal_procrustes(torch.cat(source_by_cycle, dim=0), torch.cat(target_by_cycle, dim=0))


def _alignment_metrics(source: torch.Tensor, target: torch.Tensor, rotation: torch.Tensor) -> dict[str, float]:
    aligned = source @ rotation
    cosine = F.cosine_similarity(aligned, target, dim=1)
    return {
        "raw_mean_cosine": float(F.cosine_similarity(source, target, dim=1).mean()),
        "aligned_mean_cosine": float(cosine.mean()),
        "aligned_median_cosine": float(cosine.median()),
        "aligned_p10_cosine": float(torch.quantile(cosine, 0.10)),
        "aligned_relative_error": float((aligned-target).norm()/target.norm().clamp_min(1e-12)),
        "source_rms": float(source.square().mean().sqrt()),
        "target_rms": float(target.square().mean().sqrt()),
        "aligned_rms": float(aligned.square().mean().sqrt()),
    }


def _shared_cycle_alignment_study(
    donor_inputs, donor_outputs, onecore_inputs, onecore_outputs, *, calibration_documents: int
) -> dict[str, Any]:
    """Fit one input and one output basis map per block, shared over all 3 cycles."""
    count = len(donor_inputs)
    if not (count == len(donor_outputs) == len(onecore_inputs) == len(onecore_outputs)
            and 0 < calibration_documents < count):
        raise ValueError("shared-cycle probe collections or calibration split are inconsistent")
    reports = []
    for layer, block in zip(LAYERS, range(4)):
        fit_in_s, fit_in_t = [[] for _ in range(3)], [[] for _ in range(3)]
        fit_out_s, fit_out_t = [[] for _ in range(3)], [[] for _ in range(3)]
        test_in_s, test_in_t = [[] for _ in range(3)], [[] for _ in range(3)]
        test_out_s, test_out_t = [[] for _ in range(3)], [[] for _ in range(3)]
        for doc_index in range(count):
            din, dout = donor_inputs[doc_index].get(layer, {}), donor_outputs[doc_index].get(layer, {})
            for cycle in range(3):
                tin = onecore_inputs[doc_index].get(block, {}).get(cycle, {})
                tout = onecore_outputs[doc_index].get(block, {}).get(cycle, {})
                spans = sorted(set(din).intersection(dout, tin, tout))
                bins = (fit_in_s, fit_in_t, fit_out_s, fit_out_t) if doc_index < calibration_documents \
                    else (test_in_s, test_in_t, test_out_s, test_out_t)
                for span in spans:
                    bins[0][cycle].append(din[span]); bins[1][cycle].append(tin[span])
                    bins[2][cycle].append(dout[span]); bins[3][cycle].append(tout[span])
        if any(len(fit_in_s[c]) < 256 or len(test_in_s[c]) < 128 for c in range(3)):
            raise RuntimeError(f"insufficient matched input/output word spans for donor layer {layer}")
        fis, fit, fos, fot = (
            [torch.stack(bucket[c]) for c in range(3)]
            for bucket in (fit_in_s, fit_in_t, fit_out_s, fit_out_t)
        )
        tis, tit, tos, tot = (
            [torch.stack(bucket[c]) for c in range(3)]
            for bucket in (test_in_s, test_in_t, test_out_s, test_out_t)
        )
        rin = fit_shared_cycle_rotation(fis, fit)
        rout = fit_shared_cycle_rotation(fos, fot)
        per_cycle = []
        for cycle in range(3):
            per_cycle.append({
                "cycle": cycle,
                "fit_word_spans": int(fis[cycle].shape[0]),
                "heldout_word_spans": int(tis[cycle].shape[0]),
                "input_basis": _alignment_metrics(tis[cycle], tit[cycle], rin),
                "output_basis": _alignment_metrics(tos[cycle], tot[cycle], rout),
            })
        reports.append({
            "donor_layer": layer, "onecore_unique_block": block, "cycles_tied": 3,
            "fit_word_spans_total": sum(x.shape[0] for x in fis),
            "heldout_word_spans_total": sum(x.shape[0] for x in tis),
            "shared_input_rotation": _alignment_metrics(torch.cat(tis), torch.cat(tit), rin),
            "shared_output_rotation": _alignment_metrics(torch.cat(tos), torch.cat(tot), rout),
            "input_rotation_sha256": hashlib.sha256(rin.contiguous().numpy().tobytes()).hexdigest(),
            "output_rotation_sha256": hashlib.sha256(rout.contiguous().numpy().tobytes()).hexdigest(),
            "per_cycle_heldout": per_cycle,
        })
    return {
        "method": "single_input_and_output_orthogonal_maps_fit_jointly_across_three_recurrent_cycles",
        "calibration_documents": calibration_documents, "heldout_documents": count-calibration_documents,
        "scratch_onecore_seed": 20261124, "onecore_weights_updated": False,
        "rotation_weights_saved": False, "blocks": reports,
    }


def ridge_linear_map(
    source: torch.Tensor, target: torch.Tensor, *, ridge_ratio: float = 1e-3
) -> tuple[torch.Tensor, dict[str, float]]:
    """Fit source @ map ~= target with a scale-aware ridge penalty, without gradients."""
    if source.ndim != 2 or target.ndim != 2 or source.shape[0] != target.shape[0]:
        raise ValueError("ridge map requires rank-2 source/target tensors with equal sample counts")
    if source.shape[0] < 1 or source.shape[1] < 1 or target.shape[1] < 1:
        raise ValueError("ridge map requires non-empty matrices")
    if not 0.0 < ridge_ratio <= 1.0:
        raise ValueError("ridge_ratio must be in (0, 1]")
    if not torch.isfinite(source).all() or not torch.isfinite(target).all():
        raise ValueError("ridge map inputs must be finite")
    x, y = source.detach().to(dtype=torch.float64), target.detach().to(dtype=torch.float64)
    gram = (x.T @ x) / x.shape[0]
    cross = (x.T @ y) / x.shape[0]
    scale = torch.diagonal(gram).mean().clamp_min(1e-12)
    ridge = scale * ridge_ratio
    regularized = gram + torch.eye(gram.shape[0], dtype=gram.dtype, device=gram.device) * ridge
    mapping = torch.linalg.solve(regularized, cross).to(dtype=torch.float32)
    fit_prediction = source.float() @ mapping
    fit_metrics = metrics(target.float(), fit_prediction)
    return mapping, {
        "ridge_ratio": float(ridge_ratio),
        "ridge_lambda": float(ridge),
        "fit_relative_error": fit_metrics["relative_output_error"],
        "fit_cosine_similarity": fit_metrics["cosine_similarity"],
        "samples": int(source.shape[0]),
        "source_width": int(source.shape[1]),
        "target_width": int(target.shape[1]),
    }


def transform_swiglu_weights(
    gate: torch.Tensor,
    up: torch.Tensor,
    down: torch.Tensor,
    input_map: torch.Tensor,
    output_map: torch.Tensor,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """Compose x_onecore @ C ~= x_donor and y_donor @ B ~= y_onecore."""
    if gate.ndim != 2 or up.shape != gate.shape or down.shape != (gate.shape[1], gate.shape[0]):
        raise ValueError("donor SwiGLU matrices have incompatible shapes")
    width = gate.shape[1]
    if input_map.shape != (width, width) or output_map.shape != (width, width):
        raise ValueError("input/output maps must be square model-width matrices")
    mapped_gate = gate.float() @ input_map.float().T
    mapped_up = up.float() @ input_map.float().T
    mapped_down = output_map.float().T @ down.float()
    expected = (gate.shape[0], width), (up.shape[0], width), (width, down.shape[1])
    actual = mapped_gate.shape, mapped_up.shape, mapped_down.shape
    if actual != expected or not all(torch.isfinite(x).all() for x in (mapped_gate, mapped_up, mapped_down)):
        raise ValueError("mapped SwiGLU weights have invalid shapes or non-finite values")
    return mapped_gate, mapped_up, mapped_down


def _linear_transform_metrics(source: torch.Tensor, target: torch.Tensor, mapping: torch.Tensor) -> dict[str, float]:
    return metrics(target.float(), source.float() @ mapping.float())


def _fit_shared_linear_weight_maps(
    donor_inputs,
    donor_pruned_outputs,
    onecore_inputs,
    onecore_outputs,
    pruned_weights,
    *,
    map_fit_documents: int = 36,
    selection_documents: int = 12,
    ridge_ratios: tuple[float, ...] = (1e-5, 1e-4, 1e-3, 1e-2, 1e-1),
) -> tuple[dict[str, Any], dict[float, dict[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]]]]:
    """Fit memory-only SwiGLU candidates on fit docs; reserve separate selection and final-heldout docs."""
    count = len(donor_inputs)
    if not (
        count == len(donor_pruned_outputs) == len(onecore_inputs) == len(onecore_outputs)
        and isinstance(map_fit_documents, int) and not isinstance(map_fit_documents, bool)
        and isinstance(selection_documents, int) and not isinstance(selection_documents, bool)
        and map_fit_documents > 0 and selection_documents > 0
        and map_fit_documents + selection_documents < count
    ):
        raise ValueError("ridge map fit/selection/final-heldout document splits are inconsistent")
    ratios = tuple(float(value) for value in ridge_ratios)
    if not ratios or len(set(ratios)) != len(ratios) or any(not 0.0 < value <= 1.0 for value in ratios):
        raise ValueError("ridge_ratios must be unique values in (0, 1]")
    reports = []
    candidates_by_ratio: dict[float, dict[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]]] = {
        ratio: {} for ratio in ratios
    }
    for layer, block in zip(LAYERS, range(4)):
        fit_x1, fit_xd, fit_yd, fit_y1 = [], [], [], []
        selection_x1, selection_xd, selection_yd, selection_y1 = [], [], [], []
        fit_end = map_fit_documents
        selection_end = map_fit_documents + selection_documents
        for doc_index in range(count):
            donor_in = donor_inputs[doc_index].get(layer, {})
            donor_out = donor_pruned_outputs[doc_index].get(layer, {})
            for cycle in range(3):
                one_in = onecore_inputs[doc_index].get(block, {}).get(cycle, {})
                one_out = onecore_outputs[doc_index].get(block, {}).get(cycle, {})
                spans = sorted(set(donor_in).intersection(donor_out, one_in, one_out))
                if doc_index < fit_end:
                    buckets = (fit_x1, fit_xd, fit_yd, fit_y1)
                elif doc_index < selection_end:
                    buckets = (selection_x1, selection_xd, selection_yd, selection_y1)
                else:
                    continue  # Final held-out docs are never used for fitting or hyperparameter selection.
                for span in spans:
                    buckets[0].append(one_in[span])
                    buckets[1].append(donor_in[span])
                    buckets[2].append(donor_out[span])
                    buckets[3].append(one_out[span])
        if any(len(values) < 256 for values in (fit_x1, fit_xd, fit_yd, fit_y1)):
            raise RuntimeError(f"insufficient map-fit word spans for donor layer {layer}")
        if any(len(values) < 128 for values in (selection_x1, selection_xd, selection_yd, selection_y1)):
            raise RuntimeError(f"insufficient ridge-selection word spans for donor layer {layer}")
        x1_fit, xd_fit, yd_fit, y1_fit = (
            torch.stack(values).float() for values in (fit_x1, fit_xd, fit_yd, fit_y1)
        )
        x1_selection, xd_selection, yd_selection, y1_selection = (
            torch.stack(values).float()
            for values in (selection_x1, selection_xd, selection_yd, selection_y1)
        )
        donor_gate, donor_up, donor_down = pruned_weights[layer]
        ratio_reports = []
        for ratio in ratios:
            input_map, input_fit = ridge_linear_map(x1_fit, xd_fit, ridge_ratio=ratio)
            output_map, output_fit = ridge_linear_map(yd_fit, y1_fit, ridge_ratio=ratio)
            input_selection = _linear_transform_metrics(x1_selection, xd_selection, input_map)
            output_selection = _linear_transform_metrics(yd_selection, y1_selection, output_map)
            mapped_gate, mapped_up, mapped_down = transform_swiglu_weights(
                donor_gate, donor_up, donor_down, input_map, output_map
            )
            candidates_by_ratio[ratio][block] = (
                mapped_gate.contiguous(), mapped_up.contiguous(), mapped_down.contiguous()
            )
            ratio_reports.append({
                "ridge_ratio": ratio,
                "input_map": {"fit": input_fit, "selection": input_selection},
                "output_map": {"fit": output_fit, "selection": output_selection},
                "candidate_shapes": {
                    "gate": list(mapped_gate.shape),
                    "up": list(mapped_up.shape),
                    "down": list(mapped_down.shape),
                },
                "candidate_tensor_sha256": {
                    "gate": hashlib.sha256(mapped_gate.contiguous().numpy().tobytes()).hexdigest(),
                    "up": hashlib.sha256(mapped_up.contiguous().numpy().tobytes()).hexdigest(),
                    "down": hashlib.sha256(mapped_down.contiguous().numpy().tobytes()).hexdigest(),
                },
                "candidate_weights_persisted": False,
            })
        reports.append({
            "donor_layer": layer,
            "onecore_unique_block": block,
            "cycles_tied": 3,
            "map_fit_word_spans": int(x1_fit.shape[0]),
            "selection_word_spans": int(x1_selection.shape[0]),
            "ridge_candidates": ratio_reports,
        })
    return {
        "method": "shared_three_cycle_ridge_input_and_output_coordinate_maps",
        "map_fit_documents": map_fit_documents,
        "hyperparameter_selection_documents": selection_documents,
        "final_heldout_documents": count - map_fit_documents - selection_documents,
        "ridge_ratios": list(ratios),
        "maps_are_analytic_least_squares_not_optimizer_training": True,
        "final_heldout_documents_used_for_fit_or_selection": False,
        "candidate_weights_saved_or_loaded_into_onecore": False,
        "blocks": reports,
    }, candidates_by_ratio


def select_best_ridge_ratio(selection_errors: dict[float, float]) -> float:
    """Choose a regularization value using selection-split errors only."""
    if not selection_errors:
        raise ValueError("selection_errors cannot be empty")
    normalized: dict[float, float] = {}
    for ratio, error in selection_errors.items():
        ratio = float(ratio)
        error = float(error)
        if not 0.0 < ratio <= 1.0 or not math.isfinite(error) or error < 0.0:
            raise ValueError("ridge selection requires valid ratios and finite non-negative errors")
        normalized[ratio] = error
    return min(normalized, key=lambda ratio: (normalized[ratio], ratio))


def _evaluate_candidate_mlp_tokenwise(
    documents: list[str],
    tokenizer_path: str | Path,
    seed: int,
    candidate_weights_by_ratio: dict[float, dict[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]]],
    *,
    first_document: int,
    selection_documents: int,
) -> dict[str, Any]:
    """Evaluate every memory-only candidate on selection and final-heldout tokens in one scratch-OneCore pass."""
    from tokenizers import Tokenizer
    from .config import V3Config

    cfg = V3Config()
    if not cfg.is_canonical:
        raise ValueError("candidate evaluation requires canonical corrected-spec-3")
    ratios = tuple(sorted(float(value) for value in candidate_weights_by_ratio))
    if not ratios or selection_documents < 1:
        raise ValueError("candidate sweep and selection-document count must be non-empty")
    if first_document < 0 or first_document + selection_documents >= len(documents):
        raise ValueError("selection and final-heldout ranges are outside the probe documents")
    blocks = sorted(candidate_weights_by_ratio[ratios[0]])
    if not blocks or any(set(candidate_weights_by_ratio[ratio]) != set(blocks) for ratio in ratios):
        raise ValueError("every ridge candidate must provide the same OneCore block set")
    tokenizer = Tokenizer.from_file(str(tokenizer_path))
    selected_documents = documents[first_document:]
    encoded = [tokenizer.encode(text, add_special_tokens=False) for text in selected_documents]
    ids = [item.ids[:MAX_TOKENS] for item in encoded]
    lengths_all = [len(row) for row in ids]
    if any(length < 1 for length in lengths_all):
        raise ValueError("candidate evaluation encountered an empty OneCore token sequence")
    torch.manual_seed(seed)
    model = cfg.build_model().cpu().eval()

    def empty_stats():
        return {
            "diff_sq": 0.0, "reference_sq": 0.0, "candidate_sq": 0.0,
            "dot": 0.0, "token_cosine_sum": 0.0, "tokens": 0,
        }

    accumulators = {
        split: {
            ratio: {
                block: {cycle: empty_stats() for cycle in range(cfg.recurrent_cycles)}
                for block in blocks
            }
            for ratio in ratios
        }
        for split in ("selection", "final_heldout")
    }
    for start in range(0, len(ids), BATCH):
        local_indices = list(range(start, min(start + BATCH, len(ids))))
        lengths = [lengths_all[i] for i in local_indices]
        batch = torch.zeros((len(local_indices), max(lengths)), dtype=torch.long)
        for row, local_index in enumerate(local_indices):
            batch[row, :lengths[row]] = torch.tensor(ids[local_index], dtype=torch.long)
        calls = {block: 0 for block in blocks}
        pending: dict[int, dict[float, torch.Tensor]] = {}
        handles = []

        def pre_hook_for(block_index: int):
            def hook(_module: Any, args: tuple[torch.Tensor, ...]) -> None:
                cycle = calls[block_index]
                calls[block_index] += 1
                if cycle >= cfg.recurrent_cycles:
                    raise RuntimeError("candidate MLP observed more recurrent cycles than configured")
                hidden = args[0].detach().float()
                pending[block_index] = {
                    ratio: swiglu(hidden, *candidate_weights_by_ratio[ratio][block_index])
                    for ratio in ratios
                }
            return hook

        def output_hook_for(block_index: int):
            def hook(_module: Any, _args: tuple[torch.Tensor, ...], output: torch.Tensor) -> None:
                cycle = calls[block_index] - 1
                candidate_outputs = pending.pop(block_index, None)
                if candidate_outputs is None or not 0 <= cycle < cfg.recurrent_cycles:
                    raise RuntimeError("candidate/reference MLP hook ordering is inconsistent")
                if not isinstance(output, torch.Tensor) or any(
                    prediction.shape != output.shape for prediction in candidate_outputs.values()
                ):
                    raise RuntimeError("candidate MLP output shape differs from OneCore reference")
                reference = output.detach().float()
                for row, (local_index, length) in enumerate(zip(local_indices, lengths)):
                    split = "selection" if local_index < selection_documents else "final_heldout"
                    ref_row = reference[row, :length]
                    for ratio, candidate in candidate_outputs.items():
                        pred_row = candidate[row, :length].detach().float()
                        diff = ref_row - pred_row
                        stats = accumulators[split][ratio][block_index][cycle]
                        stats["diff_sq"] += float(diff.square().sum())
                        stats["reference_sq"] += float(ref_row.square().sum())
                        stats["candidate_sq"] += float(pred_row.square().sum())
                        stats["dot"] += float((ref_row * pred_row).sum())
                        stats["token_cosine_sum"] += float(F.cosine_similarity(ref_row, pred_row, dim=-1).sum())
                        stats["tokens"] += int(length)
            return hook

        for block_index in blocks:
            module = model.blocks[block_index].mlp
            handles.append(module.register_forward_pre_hook(pre_hook_for(block_index)))
            handles.append(module.register_forward_hook(output_hook_for(block_index)))
        try:
            with torch.inference_mode():
                model.forward_hidden(batch, causal=True)
        finally:
            for handle in handles:
                handle.remove()
        if any(calls[block] != cfg.recurrent_cycles for block in calls):
            raise RuntimeError("OneCore candidate evaluation did not visit every recurrent cycle")

    def summarize_cycles(cycles: dict[int, dict[str, float]]) -> dict[str, Any]:
        per_cycle = []
        total = empty_stats()
        for cycle, stats in cycles.items():
            total = {key: total[key] + stats[key] for key in total}
            ref_norm = math.sqrt(stats["reference_sq"])
            cand_norm = math.sqrt(stats["candidate_sq"])
            per_cycle.append({
                "cycle": cycle, "tokens": stats["tokens"],
                "relative_output_error": math.sqrt(stats["diff_sq"]) / max(ref_norm, 1e-12),
                "flattened_cosine_similarity": stats["dot"] / max(ref_norm * cand_norm, 1e-12),
                "mean_token_cosine_similarity": stats["token_cosine_sum"] / max(stats["tokens"], 1),
                "reference_rms": math.sqrt(stats["reference_sq"] / max(stats["tokens"] * cfg.width, 1)),
                "candidate_rms": math.sqrt(stats["candidate_sq"] / max(stats["tokens"] * cfg.width, 1)),
            })
        ref_norm = math.sqrt(total["reference_sq"])
        cand_norm = math.sqrt(total["candidate_sq"])
        return {
            "aggregate": {
                "relative_output_error": math.sqrt(total["diff_sq"]) / max(ref_norm, 1e-12),
                "flattened_cosine_similarity": total["dot"] / max(ref_norm * cand_norm, 1e-12),
                "mean_token_cosine_similarity": total["token_cosine_sum"] / max(total["tokens"], 1),
                "reference_rms": math.sqrt(total["reference_sq"] / max(total["tokens"] * cfg.width, 1)),
                "candidate_rms": math.sqrt(total["candidate_sq"] / max(total["tokens"] * cfg.width, 1)),
                "tokens_all_cycles": total["tokens"],
            },
            "per_cycle": per_cycle,
        }

    sweep_results = {}
    for ratio in ratios:
        sweep_results[ratio] = {
            split: {
                block: summarize_cycles(accumulators[split][ratio][block])
                for block in blocks
            }
            for split in ("selection", "final_heldout")
        }
    chosen_by_block = {}
    for block in blocks:
        selection_errors = {
            ratio: sweep_results[ratio]["selection"][block]["aggregate"]["relative_output_error"]
            for ratio in ratios
        }
        selected_ratio = select_best_ridge_ratio(selection_errors)
        chosen_by_block[block] = {
            "selected_ridge_ratio": selected_ratio,
            "selection_relative_output_errors": {
                str(ratio): selection_errors[ratio] for ratio in ratios
            },
            "selection_metrics": sweep_results[selected_ratio]["selection"][block],
            "final_heldout_metrics": sweep_results[selected_ratio]["final_heldout"][block],
        }
    del model
    return {
        "method": "exact_token_level_memory_only_swiglu_candidates_on_disjoint_selection_and_final_heldout_documents",
        "map_fit_documents": first_document,
        "hyperparameter_selection_documents": selection_documents,
        "final_heldout_documents": len(documents) - first_document - selection_documents,
        "ridge_ratios": list(ratios),
        "candidate_weights_are_memory_only": True,
        "onecore_checkpoint_loaded_or_written": False,
        "onecore_weights_updated": False,
        "optimizer_updates": 0,
        "hyperparameters_selected_from_final_heldout": False,
        "sweep": [
            {
                "ridge_ratio": ratio,
                "selection_blocks": [
                    {"onecore_unique_block": block, **sweep_results[ratio]["selection"][block]}
                    for block in blocks
                ],
                "final_heldout_blocks": [
                    {"onecore_unique_block": block, **sweep_results[ratio]["final_heldout"][block]}
                    for block in blocks
                ],
            }
            for ratio in ratios
        ],
        "selected_per_block": [
            {"onecore_unique_block": block, **chosen_by_block[block]}
            for block in blocks
        ],
    }



def _fit_shared_conjugate_maps(
    donor_inputs,
    onecore_inputs,
    pruned_weights,
    *,
    map_fit_documents: int = 36,
    selection_documents: int = 12,
    ridge_ratios: tuple[float, ...] = (1e-5, 1e-4, 1e-3, 1e-2, 1e-1),
):
    """Fit OneCore->donor input map C and use C^-1 as the output map.

    This is a single residual-coordinate conjugacy: x_donor ~= x_onecore @ C,
    and f_onecore(x) = f_donor(x @ C) @ C^-1. It preserves the donor MLP
    function under one consistent change of residual coordinates.
    """
    count = len(donor_inputs)
    if not (
        count == len(onecore_inputs)
        and isinstance(map_fit_documents, int) and not isinstance(map_fit_documents, bool)
        and isinstance(selection_documents, int) and not isinstance(selection_documents, bool)
        and map_fit_documents > 0 and selection_documents > 0
        and map_fit_documents + selection_documents < count
    ):
        raise ValueError("conjugate map fit/selection/final-heldout splits are inconsistent")
    ratios = tuple(float(value) for value in ridge_ratios)
    if not ratios or len(set(ratios)) != len(ratios) or any(not 0 < value <= 1 for value in ratios):
        raise ValueError("ridge ratios must be unique values in (0, 1]")
    fit_end = map_fit_documents
    selection_end = map_fit_documents + selection_documents
    report_rows = []
    candidates_by_ratio = {ratio: {} for ratio in ratios}
    inverse_maps_by_ratio = {ratio: {} for ratio in ratios}

    for layer, block in zip(LAYERS, range(4)):
        fit_one, fit_donor = [], []
        selection_one, selection_donor = [], []
        for doc_index in range(count):
            donor_map = donor_inputs[doc_index].get(layer, {})
            for cycle in range(3):
                one_map = onecore_inputs[doc_index].get(block, {}).get(cycle, {})
                spans = sorted(set(donor_map).intersection(one_map))
                if doc_index < fit_end:
                    target_one, target_donor = fit_one, fit_donor
                elif doc_index < selection_end:
                    target_one, target_donor = selection_one, selection_donor
                else:
                    continue
                for span in spans:
                    target_one.append(one_map[span])
                    target_donor.append(donor_map[span])
        if len(fit_one) < 256 or len(selection_one) < 128:
            raise RuntimeError(f"insufficient matched spans for conjugate map on donor layer {layer}")
        x_fit, y_fit = torch.stack(fit_one).float(), torch.stack(fit_donor).float()
        x_selection, y_selection = torch.stack(selection_one).float(), torch.stack(selection_donor).float()
        donor_gate, donor_up, donor_down = pruned_weights[layer]
        ratio_rows = []
        for ratio in ratios:
            input_map, fit_metrics = ridge_linear_map(x_fit, y_fit, ridge_ratio=ratio)
            selection_metrics = _linear_transform_metrics(x_selection, y_selection, input_map)
            singular = torch.linalg.svdvals(input_map.double())
            condition = float(singular.max() / singular.min().clamp_min(1e-15))
            invalid_reason = None
            if not torch.isfinite(singular).all():
                invalid_reason = "non_finite_singular_values"
            elif float(singular.min()) <= 1e-10:
                invalid_reason = "minimum_singular_value_below_1e-10"
            elif condition > 1e10:
                invalid_reason = "condition_number_above_1e10"
            if invalid_reason is not None:
                ratio_rows.append({
                    "ridge_ratio": ratio,
                    "candidate_valid": False,
                    "invalid_reason": invalid_reason,
                    "input_map_fit": fit_metrics,
                    "input_map_selection": selection_metrics,
                    "input_map_condition_number": condition,
                    "minimum_singular_value": float(singular.min()) if torch.isfinite(singular).all() else None,
                    "candidate_weights_persisted": False,
                })
                continue
            identity = torch.eye(input_map.shape[0], dtype=torch.float64)
            inverse_map = torch.linalg.solve(input_map.double(), identity).float()
            identity_error = float((input_map.double() @ inverse_map.double() - identity).norm())
            if not math.isfinite(identity_error) or identity_error > 1e-3:
                ratio_rows.append({
                    "ridge_ratio": ratio,
                    "candidate_valid": False,
                    "invalid_reason": "inverse_residual_above_1e-3",
                    "input_map_fit": fit_metrics,
                    "input_map_selection": selection_metrics,
                    "input_map_condition_number": condition,
                    "inverse_identity_residual_frobenius": identity_error,
                    "candidate_weights_persisted": False,
                })
                continue
            mapped = transform_swiglu_weights(donor_gate, donor_up, donor_down, input_map, inverse_map)
            candidates_by_ratio[ratio][block] = tuple(value.contiguous() for value in mapped)
            inverse_maps_by_ratio[ratio][block] = inverse_map.contiguous()
            ratio_rows.append({
                "ridge_ratio": ratio,
                "candidate_valid": True,
                "input_map_fit": fit_metrics,
                "input_map_selection": selection_metrics,
                "input_map_condition_number": condition,
                "minimum_singular_value": float(singular.min()),
                "inverse_identity_residual_frobenius": identity_error,
                "input_map_sha256": hashlib.sha256(input_map.contiguous().numpy().tobytes()).hexdigest(),
                "inverse_map_sha256": hashlib.sha256(inverse_map.contiguous().numpy().tobytes()).hexdigest(),
                "candidate_shapes": {
                    "gate": list(mapped[0].shape), "up": list(mapped[1].shape), "down": list(mapped[2].shape),
                },
                "candidate_tensor_sha256": {
                    "gate": hashlib.sha256(mapped[0].contiguous().numpy().tobytes()).hexdigest(),
                    "up": hashlib.sha256(mapped[1].contiguous().numpy().tobytes()).hexdigest(),
                    "down": hashlib.sha256(mapped[2].contiguous().numpy().tobytes()).hexdigest(),
                },
                "candidate_weights_persisted": False,
            })
        report_rows.append({
            "donor_layer": layer,
            "onecore_unique_block": block,
            "cycles_tied": 3,
            "fit_word_spans": int(x_fit.shape[0]),
            "selection_word_spans": int(x_selection.shape[0]),
            "ridge_candidates": ratio_rows,
        })
    valid_ratios = [
        ratio for ratio in ratios
        if set(candidates_by_ratio[ratio]) == set(range(4))
        and set(inverse_maps_by_ratio[ratio]) == set(range(4))
    ]
    filtered_candidates = {ratio: candidates_by_ratio[ratio] for ratio in valid_ratios}
    filtered_inverses = {ratio: inverse_maps_by_ratio[ratio] for ratio in valid_ratios}
    report = {
        "method": "shared_residual_coordinate_conjugacy_onecore_to_donor_C_and_donor_to_onecore_C_inverse",
        "status": "candidates_available" if valid_ratios else "no_invertible_candidate_for_all_blocks",
        "map_fit_documents": map_fit_documents,
        "hyperparameter_selection_documents": selection_documents,
        "final_heldout_documents": count - map_fit_documents - selection_documents,
        "ridge_ratios_requested": list(ratios),
        "ridge_ratios_valid_for_all_blocks": valid_ratios,
        "invalid_candidates_are_skipped_and_recorded_not_fatal": True,
        "one_shared_map_per_unique_block_across_all_three_recurrent_cycles": True,
        "output_map_is_exact_inverse_of_input_map": True,
        "maps_fit_only_on_calibration_documents": True,
        "final_heldout_documents_used_for_fit_or_selection": False,
        "candidate_weights_saved_or_loaded_into_onecore": False,
        "blocks": report_rows,
    }
    return report, filtered_candidates, filtered_inverses


def _evaluate_conjugate_candidates(
    documents: list[str],
    tokenizer_path: str | Path,
    seed: int,
    donor_pruned_outputs,
    candidate_weights_by_ratio,
    inverse_maps_by_ratio,
    *,
    first_document: int = 36,
    selection_documents: int = 12,
    max_relative_error: float = 0.20,
    min_flattened_cosine: float = 0.95,
) -> dict[str, Any]:
    """Test transformed OneCore MLP against donor-pruned MLP output in the same mapped basis."""
    from tokenizers import Tokenizer
    from .config import V3Config

    cfg = V3Config()
    if not cfg.is_canonical:
        raise ValueError("conjugate candidate evaluation requires canonical corrected-spec-3")
    ratios = tuple(sorted(float(value) for value in candidate_weights_by_ratio))
    if not ratios or set(ratios) != set(inverse_maps_by_ratio):
        raise ValueError("conjugate candidates and inverse-map ratios must match")
    if first_document < 0 or selection_documents < 1 or first_document + selection_documents >= len(documents):
        raise ValueError("conjugate selection/final-heldout document split is invalid")
    blocks = sorted(candidate_weights_by_ratio[ratios[0]])
    if not blocks or any(set(candidate_weights_by_ratio[ratio]) != set(blocks) for ratio in ratios):
        raise ValueError("every ridge ratio must provide the same OneCore block candidates")
    if any(set(inverse_maps_by_ratio[ratio]) != set(blocks) for ratio in ratios):
        raise ValueError("every ridge ratio must provide an inverse map for every candidate block")

    tokenizer = Tokenizer.from_file(str(tokenizer_path))
    selected_documents = documents[first_document:]
    encoded = [tokenizer.encode(text, add_special_tokens=False) for text in selected_documents]
    ids = [item.ids[:MAX_TOKENS] for item in encoded]
    offsets = [list(map(tuple, item.offsets[:MAX_TOKENS])) for item in encoded]
    lengths_all = [len(row) for row in ids]
    if any(length < 1 for length in lengths_all):
        raise ValueError("conjugate evaluation encountered an empty OneCore token sequence")

    torch.manual_seed(seed)
    model = cfg.build_model().cpu().eval()

    def empty_stats():
        return {
            "diff_sq": 0.0, "reference_sq": 0.0, "candidate_sq": 0.0,
            "dot": 0.0, "token_cosine_sum": 0.0, "matched_words": 0,
        }

    accumulators = {
        split: {
            ratio: {
                block: {cycle: empty_stats() for cycle in range(cfg.recurrent_cycles)}
                for block in blocks
            }
            for ratio in ratios
        }
        for split in ("selection", "final_heldout")
    }

    for start in range(0, len(ids), BATCH):
        local_indices = list(range(start, min(start + BATCH, len(ids))))
        global_indices = [first_document + index for index in local_indices]
        lengths = [lengths_all[index] for index in local_indices]
        batch = torch.zeros((len(local_indices), max(lengths)), dtype=torch.long)
        for row, local_index in enumerate(local_indices):
            batch[row, :lengths[row]] = torch.tensor(ids[local_index], dtype=torch.long)
        calls = {block: 0 for block in blocks}
        pending: dict[int, dict[float, torch.Tensor]] = {}
        handles = []

        def pre_hook_for(block_index: int):
            def hook(_module: Any, args: tuple[torch.Tensor, ...]) -> None:
                cycle = calls[block_index]
                calls[block_index] += 1
                if cycle >= cfg.recurrent_cycles:
                    raise RuntimeError("conjugate candidate observed too many recurrent cycles")
                hidden = args[0].detach().float()
                pending[block_index] = {
                    ratio: swiglu(hidden, *candidate_weights_by_ratio[ratio][block_index])
                    for ratio in ratios
                }
            return hook

        def output_hook_for(block_index: int):
            def hook(_module: Any, _args: tuple[torch.Tensor, ...], _output: torch.Tensor) -> None:
                cycle = calls[block_index] - 1
                candidates = pending.pop(block_index, None)
                if candidates is None or not 0 <= cycle < cfg.recurrent_cycles:
                    raise RuntimeError("conjugate candidate hook order is inconsistent")
                layer = LAYERS[blocks.index(block_index)]
                for row, (local_index, global_index, length) in enumerate(
                    zip(local_indices, global_indices, lengths)
                ):
                    split = "selection" if local_index < selection_documents else "final_heldout"
                    donor_words = donor_pruned_outputs[global_index].get(layer, {})
                    predicted_by_ratio = {
                        ratio: _pool_word_vectors(
                            documents[global_index], prediction[row, :length], offsets[local_index]
                        )
                        for ratio, prediction in candidates.items()
                    }
                    for ratio, predicted_words in predicted_by_ratio.items():
                        inverse_map = inverse_maps_by_ratio[ratio][block_index]
                        common = sorted(set(predicted_words).intersection(donor_words))
                        if not common:
                            continue
                        candidate = torch.stack([predicted_words[span] for span in common]).float()
                        donor = torch.stack([donor_words[span] for span in common]).float()
                        reference = donor @ inverse_map.float()
                        if reference.shape != candidate.shape:
                            raise RuntimeError("mapped donor target and OneCore candidate shapes differ")
                        diff = reference - candidate
                        stats = accumulators[split][ratio][block_index][cycle]
                        stats["diff_sq"] += float(diff.square().sum())
                        stats["reference_sq"] += float(reference.square().sum())
                        stats["candidate_sq"] += float(candidate.square().sum())
                        stats["dot"] += float((reference * candidate).sum())
                        stats["token_cosine_sum"] += float(F.cosine_similarity(reference, candidate, dim=1).sum())
                        stats["matched_words"] += int(len(common))
            return hook

        for block_index in blocks:
            module = model.blocks[block_index].mlp
            handles.append(module.register_forward_pre_hook(pre_hook_for(block_index)))
            handles.append(module.register_forward_hook(output_hook_for(block_index)))
        try:
            with torch.inference_mode():
                model.forward_hidden(batch, causal=True)
        finally:
            for handle in handles:
                handle.remove()
        if any(calls[block] != cfg.recurrent_cycles for block in calls):
            raise RuntimeError("OneCore conjugate evaluation missed a recurrent cycle")

    def summarize(cycles: dict[int, dict[str, float]]) -> dict[str, Any]:
        total = empty_stats()
        per_cycle = []
        for cycle, stats in cycles.items():
            total = {key: total[key] + stats[key] for key in total}
            ref_norm = math.sqrt(stats["reference_sq"])
            cand_norm = math.sqrt(stats["candidate_sq"])
            per_cycle.append({
                "cycle": cycle,
                "matched_words": int(stats["matched_words"]),
                "relative_output_error": math.sqrt(stats["diff_sq"]) / max(ref_norm, 1e-12),
                "flattened_cosine_similarity": stats["dot"] / max(ref_norm * cand_norm, 1e-12),
                "mean_word_cosine_similarity": stats["token_cosine_sum"] / max(stats["matched_words"], 1),
            })
        ref_norm = math.sqrt(total["reference_sq"])
        cand_norm = math.sqrt(total["candidate_sq"])
        return {
            "aggregate": {
                "matched_words_all_cycles": int(total["matched_words"]),
                "relative_output_error": math.sqrt(total["diff_sq"]) / max(ref_norm, 1e-12),
                "flattened_cosine_similarity": total["dot"] / max(ref_norm * cand_norm, 1e-12),
                "mean_word_cosine_similarity": total["token_cosine_sum"] / max(total["matched_words"], 1),
            },
            "per_cycle": per_cycle,
        }

    sweep = {}
    for ratio in ratios:
        sweep[ratio] = {
            split: {
                block: summarize(accumulators[split][ratio][block])
                for block in blocks
            }
            for split in ("selection", "final_heldout")
        }

    selected = []
    for block in blocks:
        selection_errors = {
            ratio: sweep[ratio]["selection"][block]["aggregate"]["relative_output_error"]
            for ratio in ratios
        }
        selected_ratio = select_best_ridge_ratio(selection_errors)
        final_metrics = sweep[selected_ratio]["final_heldout"][block]
        final_aggregate = final_metrics["aggregate"]
        passed = (
            final_aggregate["relative_output_error"] <= max_relative_error
            and final_aggregate["flattened_cosine_similarity"] >= min_flattened_cosine
        )
        selected.append({
            "onecore_unique_block": block,
            "donor_layer": LAYERS[blocks.index(block)],
            "selected_ridge_ratio": selected_ratio,
            "selection_relative_output_errors": {str(r): selection_errors[r] for r in ratios},
            "selection_metrics": sweep[selected_ratio]["selection"][block],
            "final_heldout_metrics": final_metrics,
            "mlp_transfer_gate_passed": passed,
        })
    all_mlp_gates = all(item["mlp_transfer_gate_passed"] for item in selected)
    del model
    return {
        "method": "function_preserving_shared_input_C_output_C_inverse_conjugacy",
        "map_fit_documents": first_document,
        "hyperparameter_selection_documents": selection_documents,
        "final_heldout_documents": len(documents) - first_document - selection_documents,
        "ridge_ratios": list(ratios),
        "candidate_weights_are_memory_only": True,
        "comparison_target": "activation-pruned donor MLP output mapped by the same fitted input-map inverse into OneCore residual coordinates",
        "no_scratch_onecore_mlp_output_used_as_transfer_target": True,
        "mlp_transfer_gate_thresholds": {
            "max_relative_output_error": max_relative_error,
            "min_flattened_cosine_similarity": min_flattened_cosine,
        },
        "mlp_transfer_gate_passed_all_blocks": all_mlp_gates,
        "whole_model_quality_gate_passed": False,
        "approved_for_grafting": False,
        "onecore_checkpoint_loaded_or_written": False,
        "onecore_weights_updated": False,
        "optimizer_updates": 0,
        "sweep": [
            {
                "ridge_ratio": ratio,
                "selection_blocks": [
                    {"onecore_unique_block": block, **sweep[ratio]["selection"][block]}
                    for block in blocks
                ],
                "final_heldout_blocks": [
                    {"onecore_unique_block": block, **sweep[ratio]["final_heldout"][block]}
                    for block in blocks
                ],
            }
            for ratio in ratios
        ],
        "selected_per_block": selected,
        "decision": "MLP transfer gate is a necessary stage only; full OneCore held-out evaluation and owner promotion decision remain required before any weight import",
    }


def _sample_rows_evenly(values: torch.Tensor, limit: int) -> torch.Tensor:
    if values.ndim != 2 or limit < 1:
        raise ValueError("row sampling requires a matrix and a positive limit")
    if values.shape[0] <= limit:
        return values
    indices = torch.linspace(0, values.shape[0] - 1, steps=limit).round().long().unique()
    return values.index_select(0, indices)


def _solve_regularized_neuron_scales(
    gram: torch.Tensor,
    rhs: torch.Tensor,
    ridge: torch.Tensor,
    *,
    max_iterations: int,
    tolerance: float,
) -> tuple[torch.Tensor, int, float]:
    """Solve (G + ridge I) alpha = rhs + ridge 1 by diagonally preconditioned CG."""
    if gram.ndim != 2 or gram.shape[0] != gram.shape[1] or rhs.shape != (gram.shape[0],):
        raise ValueError("neuron-scale normal equations have incompatible shapes")
    if not torch.isfinite(gram).all() or not torch.isfinite(rhs).all():
        raise ValueError("neuron-scale normal equations must be finite")
    if not torch.isfinite(ridge) or float(ridge) <= 0:
        raise ValueError("neuron-scale ridge must be finite and positive")
    diagonal = gram.diagonal() + ridge
    if not torch.isfinite(diagonal).all() or torch.any(diagonal <= 0):
        raise ValueError("neuron-scale normal equations have an invalid diagonal")

    def matvec(vector: torch.Tensor) -> torch.Tensor:
        return gram @ vector + ridge * vector

    regularized_rhs = rhs + ridge
    solution = torch.ones_like(rhs)
    residual = regularized_rhs - matvec(solution)
    preconditioned = residual / diagonal
    direction = preconditioned.clone()
    residual_inner = torch.dot(residual, preconditioned)
    rhs_norm = torch.linalg.vector_norm(regularized_rhs).clamp_min(1e-20)
    iterations = 0
    for iteration in range(1, max_iterations + 1):
        projected = matvec(direction)
        denominator = torch.dot(direction, projected)
        if not torch.isfinite(denominator) or float(denominator) <= 1e-30:
            break
        step = residual_inner / denominator
        solution = solution + step * direction
        residual = residual - step * projected
        iterations = iteration
        if torch.linalg.vector_norm(residual) <= tolerance * rhs_norm:
            break
        next_preconditioned = residual / diagonal
        next_inner = torch.dot(residual, next_preconditioned)
        if not torch.isfinite(next_inner) or float(next_inner) <= 0:
            break
        direction = next_preconditioned + (next_inner / residual_inner) * direction
        residual_inner = next_inner

    relative_residual = float(torch.linalg.vector_norm(residual) / rhs_norm)
    return solution, iterations, relative_residual


def fit_pruned_down_projection(
    gate: torch.Tensor,
    up: torch.Tensor,
    down: torch.Tensor,
    fit_inputs: torch.Tensor,
    selection_inputs: torch.Tensor,
    heldout_inputs: torch.Tensor,
    *,
    target_hidden: int = TARGET_HIDDEN,
    ridge_ratios: tuple[float, ...] = (1e-4, 1e-3, 1e-2, 1e-1, 1.0),
    max_fit_tokens: int = 4096,
    max_selection_tokens: int = 1024,
    max_iterations: int = 120,
    tolerance: float = 1e-6,
    max_abs_scale: float = 4.0,
) -> tuple[dict[str, Any], tuple[torch.Tensor, torch.Tensor, torch.Tensor]]:
    """Refit retained down-projection columns against donor outputs using disjoint splits."""
    gate = gate.detach().to(device="cpu", dtype=torch.float32).contiguous()
    up = up.detach().to(device="cpu", dtype=torch.float32).contiguous()
    down = down.detach().to(device="cpu", dtype=torch.float32).contiguous()
    fit_inputs = fit_inputs.detach().to(device="cpu", dtype=torch.float32).contiguous()
    selection_inputs = selection_inputs.detach().to(device="cpu", dtype=torch.float32).contiguous()
    heldout_inputs = heldout_inputs.detach().to(device="cpu", dtype=torch.float32).contiguous()
    if gate.ndim != 2 or up.shape != gate.shape or down.shape != (gate.shape[1], gate.shape[0]):
        raise ValueError("donor SwiGLU tensors have incompatible shapes")
    if isinstance(target_hidden, bool) or not isinstance(target_hidden, int) or not 1 <= target_hidden < gate.shape[0]:
        raise ValueError("target hidden width must be positive and smaller than donor width")
    if any(value.ndim != 2 or value.shape[1] != gate.shape[1] or value.shape[0] < 1
           for value in (fit_inputs, selection_inputs, heldout_inputs)):
        raise ValueError("fit, selection and held-out inputs must be non-empty [tokens, model_width] matrices")
    if not all(torch.isfinite(value).all() for value in (gate, up, down, fit_inputs, selection_inputs, heldout_inputs)):
        raise ValueError("donor weights and reconstruction inputs must be finite")
    if not ridge_ratios or any(not math.isfinite(float(value)) or float(value) <= 0 for value in ridge_ratios):
        raise ValueError("ridge ratios must be a non-empty sequence of finite positive values")
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 1
        for value in (max_fit_tokens, max_selection_tokens, max_iterations)
    ):
        raise ValueError("fit, selection and conjugate-gradient token/iteration budgets must be positive integers")
    if not math.isfinite(tolerance) or tolerance <= 0:
        raise ValueError("conjugate-gradient iteration and tolerance settings are invalid")
    if not math.isfinite(max_abs_scale) or max_abs_scale <= 0:
        raise ValueError("maximum absolute neuron scale must be finite and positive")

    keep = select_neurons(activation_scores(gate, up, down, fit_inputs), target_hidden)
    kept_gate, kept_up, kept_down = gate[keep], up[keep], down[:, keep]
    fit_rows = _sample_rows_evenly(fit_inputs, max_fit_tokens)
    selection_rows = _sample_rows_evenly(selection_inputs, max_selection_tokens)
    fit_features = F.silu(F.linear(fit_rows, kept_gate)) * F.linear(fit_rows, kept_up)
    fit_reference = swiglu(fit_rows, gate, up, down)
    selection_features = F.silu(F.linear(selection_rows, kept_gate)) * F.linear(selection_rows, kept_up)
    selection_reference = swiglu(selection_rows, gate, up, down)
    baseline_selection = metrics(selection_reference, F.linear(selection_features, kept_down))

    # The neuron-output Gram factorizes as G_ij=<h_i,h_j><down_i,down_j>.
    # This avoids materializing one full token-by-output tensor per neuron.
    feature_gram = fit_features.T @ fit_features
    output_gram = kept_down.T @ kept_down
    gram = (feature_gram * output_gram).to(torch.float64).contiguous()
    cross_outputs = fit_features.T @ fit_reference
    rhs = (kept_down.T * cross_outputs).sum(dim=1).to(torch.float64)
    ridge_base = gram.diagonal().mean().clamp_min(1e-12)

    candidates: list[dict[str, Any]] = []
    best: dict[str, Any] | None = None
    for raw_ratio in ridge_ratios:
        ratio = float(raw_ratio)
        ridge = ridge_base * ratio
        scales, iterations, residual = _solve_regularized_neuron_scales(
            gram, rhs, ridge, max_iterations=max_iterations, tolerance=tolerance,
        )
        clipped = scales.clamp(-max_abs_scale, max_abs_scale)
        candidate_down = kept_down * clipped.to(dtype=kept_down.dtype).unsqueeze(0)
        candidate_metrics = metrics(selection_reference, F.linear(selection_features, candidate_down))
        row = {
            "ridge_ratio": ratio,
            "selection_metrics": candidate_metrics,
            "solver_iterations": iterations,
            "solver_relative_residual": residual,
            "scale_min": float(clipped.min()),
            "scale_max": float(clipped.max()),
            "scale_mean_absolute_deviation_from_one": float((clipped - 1.0).abs().mean()),
            "scale_clipped_count": int((clipped != scales).sum()),
        }
        candidates.append(row)
        if residual <= 1e-3 and (
            best is None
            or candidate_metrics["relative_output_error"] < best["row"]["selection_metrics"]["relative_output_error"]
        ):
            best = {"row": row, "scales": clipped}

    heldout_reference = swiglu(heldout_inputs, gate, up, down)
    heldout_features = F.silu(F.linear(heldout_inputs, kept_gate)) * F.linear(heldout_inputs, kept_up)
    baseline_heldout = metrics(heldout_reference, F.linear(heldout_features, kept_down))
    selected_scales = torch.ones((target_hidden,), dtype=torch.float32)
    selected_ratio: float | None = None
    selected_selection = baseline_selection
    selected_heldout = baseline_heldout
    accepted = False
    fallback_reason = "no_converged_ridge_candidate"
    best_ridge_candidate_heldout_metrics = None
    best_ridge_candidate_heldout_non_degradation = None
    if best is not None:
        candidate_down = kept_down * best["scales"].to(dtype=kept_down.dtype).unsqueeze(0)
        candidate_selection = best["row"]["selection_metrics"]
        candidate_heldout = metrics(heldout_reference, F.linear(heldout_features, candidate_down))
        selection_improved = (
            candidate_selection["relative_output_error"] < baseline_selection["relative_output_error"] - 1e-8
        )
        best_ridge_candidate_heldout_metrics = candidate_heldout
        final_non_degradation = (
            candidate_heldout["relative_output_error"] <= baseline_heldout["relative_output_error"] * 1.05 + 1e-8
        )
        best_ridge_candidate_heldout_non_degradation = bool(final_non_degradation)
        # Parameter choice is made only on the disjoint selection split. The final
        # held-out split is reported once and can block candidate export, but never
        # changes the fitted scales or selects a fallback tensor set.
        if selection_improved:
            selected_scales = best["scales"].to(dtype=torch.float32)
            selected_ratio = float(best["row"]["ridge_ratio"])
            selected_selection = candidate_selection
            selected_heldout = candidate_heldout
            accepted = True
            fallback_reason = None
        else:
            fallback_reason = "ridge_rescaling_did_not_improve_disjoint_selection_error"

    selected_down = kept_down * selected_scales.to(dtype=kept_down.dtype).unsqueeze(0)
    report = {
        "method": "activation_aware_pruning_with_donor_target_down_column_ridge",
        "donor_hidden_width": int(gate.shape[0]),
        "target_hidden_width": int(target_hidden),
        "fit_tokens_available": int(fit_inputs.shape[0]),
        "fit_tokens_used": int(fit_rows.shape[0]),
        "selection_tokens_available": int(selection_inputs.shape[0]),
        "selection_tokens_used": int(selection_rows.shape[0]),
        "final_heldout_tokens": int(heldout_inputs.shape[0]),
        "fit_targets": "original pinned donor SwiGLU MLP outputs only",
        "selection_targets": "original pinned donor SwiGLU MLP outputs only",
        "heldout_used_for_fit_or_ridge_selection": False,
        "heldout_used_for_parameter_selection_or_fallback": False,
        "ridge_candidates": candidates,
        "selected_ridge_ratio": selected_ratio,
        "baseline_selection_metrics": baseline_selection,
        "selected_selection_metrics": selected_selection,
        "baseline_final_heldout_metrics": baseline_heldout,
        "best_ridge_candidate_final_heldout_metrics": best_ridge_candidate_heldout_metrics,
        "best_ridge_candidate_final_heldout_non_degradation_gate_passed": best_ridge_candidate_heldout_non_degradation,
        "selected_final_heldout_metrics": selected_heldout,
        "selection_improved": bool(selected_selection["relative_output_error"] < baseline_selection["relative_output_error"] - 1e-8),
        "final_heldout_non_degradation_gate_passed": bool(
            selected_heldout["relative_output_error"] <= baseline_heldout["relative_output_error"] * 1.05 + 1e-8
        ),
        "accepted": accepted,
        "accepted_on_selection_split": accepted,
        "fallback_reason": fallback_reason,
        "applied_scale_min": float(selected_scales.min()),
        "applied_scale_max": float(selected_scales.max()),
        "applied_scale_mean_absolute_deviation_from_one": float((selected_scales - 1.0).abs().mean()),
        "selected_neuron_indices_sha256": hashlib.sha256(keep.contiguous().numpy().tobytes()).hexdigest(),
        "weights_persisted": False,
        "optimizer_updates": 0,
    }
    return report, (kept_gate.contiguous(), kept_up.contiguous(), selected_down.contiguous())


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


@torch.no_grad()
def apply_donor_mlp_weights_in_memory(
    model: Any,
    candidate_weights: dict[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]],
) -> dict[str, Any]:
    """Copy decomposed donor SwiGLU tensors into one temporary OneCore instance.

    This is an in-memory experiment only: it never writes model/checkpoint files,
    creates an optimizer, or changes tensor dimensions or parameter count.
    """
    cfg = getattr(model, "cfg", None)
    if cfg is None or len(getattr(model, "blocks", ())) != cfg.unique_blocks:
        raise ValueError("candidate target is not a compatible OneCore model")
    expected_blocks = set(range(cfg.unique_blocks))
    if set(candidate_weights) != expected_blocks:
        raise ValueError("donor candidate must cover every unique OneCore block exactly once")
    expected_shapes = (
        (cfg.hidden_size, cfg.width),
        (cfg.hidden_size, cfg.width),
        (cfg.width, cfg.hidden_size),
    )
    before_parameters = int(model.count_parameters())
    tensor_hashes: dict[str, dict[str, str]] = {}
    for block_index in range(cfg.unique_blocks):
        tensors = candidate_weights[block_index]
        if len(tensors) != 3:
            raise ValueError(f"block {block_index} must provide gate, up and down tensors")
        normalized = tuple(value.detach().to(device="cpu", dtype=torch.float32).contiguous() for value in tensors)
        for name, tensor, shape in zip(("gate", "up", "down"), normalized, expected_shapes):
            if tuple(tensor.shape) != shape or not torch.isfinite(tensor).all():
                raise ValueError(f"block {block_index} {name} tensor has invalid shape or values")
        module = model.blocks[block_index].mlp
        for parameter, tensor in zip((module.gate.weight, module.up.weight, module.down.weight), normalized):
            parameter.copy_(tensor.to(dtype=parameter.dtype))
        tensor_hashes[str(block_index)] = {
            name: hashlib.sha256(tensor.numpy().tobytes()).hexdigest()
            for name, tensor in zip(("gate", "up", "down"), normalized)
        }
    after_parameters = int(model.count_parameters())
    if before_parameters != after_parameters:
        raise RuntimeError("donor MLP transplant unexpectedly changed OneCore parameter count")
    return {
        "unique_blocks": cfg.unique_blocks,
        "recurrent_cycles": cfg.recurrent_cycles,
        "parameters_before": before_parameters,
        "parameters_after": after_parameters,
        "parameter_count_unchanged": True,
        "tensor_sha256": tensor_hashes,
        "weights_persisted": False,
        "checkpoint_written": False,
    }



def _scale_swiglu_down_projection(
    weights: tuple[torch.Tensor, torch.Tensor, torch.Tensor],
    scale: float,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """Scale only SwiGLU's output projection; this scales its output exactly."""
    scale = float(scale)
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError("SwiGLU output scale must be finite and positive")
    gate, up, down = weights
    if gate.ndim != 2 or up.shape != gate.shape or down.shape != (gate.shape[1], gate.shape[0]):
        raise ValueError("incompatible SwiGLU weights for output scaling")
    if not all(torch.isfinite(value).all() for value in (gate, up, down)):
        raise ValueError("SwiGLU weights must be finite before output scaling")
    return gate, up, down * scale


def _run_onecore_text_diagnostic(
    documents: list[str],
    tokenizer_path: str | Path,
    seed: int,
    candidate_weights: dict[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]] | None,
    *,
    include_nll: bool,
) -> dict[str, Any]:
    """Measure OneCore MLP RMS and, optionally, next-token NLL without updates."""
    from tokenizers import Tokenizer
    from .config import V3Config

    cfg = V3Config()
    if not cfg.is_canonical or len(documents) < 1:
        raise ValueError("diagnostic requires canonical OneCore and non-empty documents")
    tokenizer = Tokenizer.from_file(str(tokenizer_path))
    encoded = [tokenizer.encode(text, add_special_tokens=False) for text in documents]
    ids = [item.ids[:MAX_TOKENS] for item in encoded]
    lengths_all = [len(row) for row in ids]
    if any(length < 2 for length in lengths_all):
        raise ValueError("diagnostic documents require at least two OneCore tokens")

    torch.manual_seed(seed)
    model = cfg.build_model().cpu().eval()
    transplant = None
    if candidate_weights is not None:
        transplant = apply_donor_mlp_weights_in_memory(model, candidate_weights)

    stats = {
        index: {"calls": 0, "sum_sq": 0.0, "elements": 0, "finite": True}
        for index in range(cfg.unique_blocks)
    }
    handles = []

    def hook_for(index: int):
        def hook(_module: Any, _args: tuple[torch.Tensor, ...], output: torch.Tensor) -> None:
            state = stats[index]
            values = output.detach().float()
            state["calls"] += 1
            state["finite"] = bool(state["finite"] and torch.isfinite(values).all())
            state["sum_sq"] += float(values.square().sum())
            state["elements"] += int(values.numel())
        return hook

    for index, block in enumerate(model.blocks):
        handles.append(block.mlp.register_forward_hook(hook_for(index)))

    total_nll, total_tokens = 0.0, 0
    finite_logits = True
    batch_count = 0
    try:
        with torch.inference_mode():
            for start in range(0, len(ids), BATCH):
                local = list(range(start, min(start + BATCH, len(ids))))
                lengths = [lengths_all[index] for index in local]
                batch = torch.zeros((len(local), max(lengths)), dtype=torch.long)
                for row, local_index in enumerate(local):
                    batch[row, :lengths[row]] = torch.tensor(ids[local_index], dtype=torch.long)
                inputs, targets = batch[:, :-1], batch[:, 1:]
                valid = torch.arange(targets.shape[1]).unsqueeze(0) < (
                    torch.tensor(lengths, dtype=torch.long).unsqueeze(1) - 1
                )
                hidden = model.forward_hidden(inputs, causal=True)
                if include_nll:
                    logits = model.lm_head(hidden).float()
                    finite_logits = bool(finite_logits and torch.isfinite(logits).all())
                    per_token = F.cross_entropy(
                        logits.reshape(-1, cfg.vocab_size), targets.reshape(-1), reduction="none"
                    ).view_as(targets)
                    total_nll += float((per_token * valid).sum())
                    total_tokens += int(valid.sum())
                batch_count += 1
    finally:
        for handle in handles:
            handle.remove()

    rms = {
        str(index): math.sqrt(state["sum_sq"] / max(1, state["elements"]))
        for index, state in stats.items()
    }
    result = {
        "documents": len(documents),
        "mlp_output_rms_by_block": rms,
        "mlp_outputs_finite": all(bool(state["finite"]) for state in stats.values()),
        "mlp_hook_calls_by_block": {str(index): int(state["calls"]) for index, state in stats.items()},
        "expected_hook_calls_per_block": batch_count * cfg.recurrent_cycles,
        "graft_metadata": transplant,
        "optimizer_updates": 0,
        "checkpoint_written": False,
    }
    if include_nll:
        if total_tokens < 1:
            raise RuntimeError("text diagnostic produced no next-token prediction targets")
        mean_nll = total_nll / total_tokens
        result.update({
            "mean_next_token_nll": mean_nll,
            "perplexity": math.exp(min(mean_nll, 80.0)),
            "heldout_prediction_tokens": total_tokens,
            "finite_logits": finite_logits,
        })
    return result


def _candidate_export_gate_failures(result: dict[str, Any]) -> list[str]:
    required = (
        "finite_and_bounded_activation_screen_passed",
        "five_percent_nll_non_degradation_screen_passed",
        "donor_mlp_reconstruction_screen_passed",
    )
    return [name for name in required if result.get(name) is not True]


def _evaluate_calibrated_activation_graft(
    documents: list[str],
    tokenizer_path: str | Path,
    seed: int,
    activation_weights: dict[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]],
    *,
    first_document: int,
    selection_documents: int = 0,
    candidate_output: str | Path | None = None,
    run_id: str = "",
    probe_revision: str = "",
    probe_document_set_sha256: str = "",
    calibration_metadata: dict[str, Any] | None = None,
    method: str = "activation_pruned_donor_swiglu_with_per_block_down_projection_rms_calibration",
) -> dict[str, Any]:
    """Fit output RMS on calibration TRAIN docs and keep selection/final heldout disjoint."""
    if first_document < 1 or selection_documents < 0 or first_document + selection_documents >= len(documents):
        raise ValueError("calibration/selection/held-out document split is invalid")
    calibration_documents = documents[:first_document]
    selection_rows = documents[first_document:first_document + selection_documents]
    heldout_documents = documents[first_document + selection_documents:]

    baseline_calibration = _run_onecore_text_diagnostic(
        calibration_documents, tokenizer_path, seed, None, include_nll=False
    )
    raw_calibration = _run_onecore_text_diagnostic(
        calibration_documents, tokenizer_path, seed, activation_weights, include_nll=False
    )

    scales: dict[int, float] = {}
    calibration_rows = {}
    scaled_weights = {}
    for block in range(4):
        baseline_rms = baseline_calibration["mlp_output_rms_by_block"][str(block)]
        donor_rms = raw_calibration["mlp_output_rms_by_block"][str(block)]
        scale = baseline_rms / max(donor_rms, 1e-12)
        if not math.isfinite(scale) or not 0.01 <= scale <= 10.0:
            raise ValueError(f"calibration scale for block {block} is outside safe bounds: {scale}")
        scales[block] = scale
        calibration_rows[str(block)] = {
            "scratch_mlp_output_rms": baseline_rms,
            "raw_donor_mlp_output_rms": donor_rms,
            "down_projection_scale": scale,
        }
        scaled_weights[block] = _scale_swiglu_down_projection(activation_weights[block], scale)

    heldout_scratch = _run_onecore_text_diagnostic(
        heldout_documents, tokenizer_path, seed, None, include_nll=True
    )
    selection_diagnostics = None
    if selection_rows:
        selection_scratch = _run_onecore_text_diagnostic(
            selection_rows, tokenizer_path, seed, None, include_nll=True
        )
        selection_calibrated = _run_onecore_text_diagnostic(
            selection_rows, tokenizer_path, seed, scaled_weights, include_nll=True
        )
        selection_diagnostics = {
            "documents": len(selection_rows),
            "scratch_mean_next_token_nll": selection_scratch["mean_next_token_nll"],
            "candidate_mean_next_token_nll": selection_calibrated["mean_next_token_nll"],
            "candidate_finite_logits": selection_calibrated["finite_logits"],
            "used_for_down_projection_ridge_selection": calibration_metadata is not None,
            "used_for_onecore_rms_scale_fit": False,
        }
    heldout_calibrated = _run_onecore_text_diagnostic(
        heldout_documents, tokenizer_path, seed, scaled_weights, include_nll=True
    )
    ratios = {
        str(block): heldout_calibrated["mlp_output_rms_by_block"][str(block)]
        / max(heldout_scratch["mlp_output_rms_by_block"][str(block)], 1e-12)
        for block in range(4)
    }
    nll_ratio = (
        heldout_calibrated["mean_next_token_nll"]
        / max(heldout_scratch["mean_next_token_nll"], 1e-12)
    )
    finite_and_bounded = (
        heldout_calibrated["finite_logits"]
        and heldout_calibrated["mlp_outputs_finite"]
        and all(
            calls == heldout_calibrated["expected_hook_calls_per_block"]
            for calls in heldout_calibrated["mlp_hook_calls_by_block"].values()
        )
        and all(0.5 <= value <= 2.0 for value in ratios.values())
    )
    donor_mlp_reconstruction_screen_passed = calibration_metadata is None or (
        len(calibration_metadata) == len(LAYERS)
        and all(
            record.get("accepted_on_selection_split") is True
            and record.get("final_heldout_non_degradation_gate_passed") is True
            for record in calibration_metadata.values()
        )
    )
    result = {
        "method": method,
        "calibration": {
            "source": PROBE_REPO,
            "config": PROBE_CONFIG,
            "split": PROBE_SPLIT,
            "documents": len(calibration_documents),
            "selection_documents": len(selection_rows),
            "heldout_documents_used_for_scale_fit": False,
            "per_block": calibration_rows,
            "scratch_outputs_finite": baseline_calibration["mlp_outputs_finite"],
            "raw_donor_outputs_finite": raw_calibration["mlp_outputs_finite"],
            **({"down_projection_reconstruction": calibration_metadata} if calibration_metadata is not None else {}),
        },
        "selection": {
            "documents": len(selection_rows),
            "used_for_scale_fit": False,
            "used_for_final_heldout_evaluation": False,
        },
        "selection_diagnostics": selection_diagnostics,
        "heldout": {
            "source": PROBE_REPO,
            "config": PROBE_CONFIG,
            "split": PROBE_SPLIT,
            "documents": len(heldout_documents),
            "heldout_prediction_tokens": heldout_calibrated["heldout_prediction_tokens"],
            "raw_text_persisted": False,
            "used_for_scale_fit": False,
        },
        "scratch_heldout": heldout_scratch,
        "calibrated_graft_heldout": heldout_calibrated,
        "heldout_mlp_rms_ratio_vs_scratch_by_block": ratios,
        "relative_nll_change_vs_scratch": nll_ratio - 1.0,
        "finite_and_bounded_activation_screen_passed": bool(finite_and_bounded),
        "five_percent_nll_non_degradation_screen_passed": bool(nll_ratio <= 1.05),
        "donor_mlp_reconstruction_screen_passed": bool(donor_mlp_reconstruction_screen_passed),
        "preliminary_graft_screen_passed": bool(
            finite_and_bounded and nll_ratio <= 1.05 and donor_mlp_reconstruction_screen_passed
        ),
        "whole_model_quality_gate_passed": False,
        "approved_for_checkpoint_promotion": False,
        "canonical_onecore_weights_modified": False,
        "checkpoint_written": False,
        "optimizer_updates": 0,
        "distillation": False,
    }
    if candidate_output is not None:
        failed_gates = _candidate_export_gate_failures(result)
        result["candidate_exported"] = False
        result["candidate_export_blocked_reasons"] = failed_gates
        if not failed_gates:
            try:
                from .candidate import save_calibrated_mlp_candidate
                from .config import V3Config

                config = V3Config()
                exported = save_calibrated_mlp_candidate(
                    candidate_output,
                    weights=scaled_weights,
                    config=config,
                    tokenizer_sha256=sha256_file(tokenizer_path),
                    donor_repo_id=DONOR_REPO,
                    donor_revision=DONOR_REVISION,
                    donor_weight_sha256=DONOR_SHA256,
                    donor_layers=LAYERS,
                    probe_repo_id=PROBE_REPO,
                    probe_config=PROBE_CONFIG,
                    probe_split=PROBE_SPLIT,
                    probe_revision=probe_revision,
                    probe_document_set_sha256=probe_document_set_sha256,
                    run_id=run_id,
                    method=result["method"],
                    calibration=result["calibration"],
                    heldout=result["heldout"],
                    evaluation={
                        "preliminary_graft_screen_passed": result["preliminary_graft_screen_passed"],
                        "finite_and_bounded_activation_screen_passed": result["finite_and_bounded_activation_screen_passed"],
                        "five_percent_nll_non_degradation_screen_passed": result["five_percent_nll_non_degradation_screen_passed"],
                        "donor_mlp_reconstruction_screen_passed": result["donor_mlp_reconstruction_screen_passed"],
                        "relative_nll_change_vs_scratch": result["relative_nll_change_vs_scratch"],
                        "heldout_mlp_rms_ratio_vs_scratch_by_block": result["heldout_mlp_rms_ratio_vs_scratch_by_block"],
                        "whole_model_quality_gate_passed": False,
                    },
                )
                result["candidate_artifact"] = exported
                result["candidate_exported"] = True
            except Exception as exc:
                # Preserve the complete scientific report even when candidate
                # serialization or lineage validation fails. Never upload a
                # partial tensor file from a failed atomic export.
                result["candidate_export_error"] = f"{type(exc).__name__}: {exc}"
                try:
                    Path(candidate_output).unlink(missing_ok=True)
                except OSError as cleanup_exc:
                    result["candidate_export_cleanup_error"] = f"{type(cleanup_exc).__name__}: {cleanup_exc}"

    return result

def _evaluate_direct_mlp_grafts(
    documents: list[str],
    tokenizer_path: str | Path,
    seed: int,
    candidate_variants: dict[
        str, dict[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]]
    ],
    *,
    first_document: int,
) -> dict[str, Any]:
    """Screen direct 3072->2730 donor MLP grafts in memory on held-out TRAIN text.

    The comparison is deliberately between identical-seed OneCore instances:
    scratch initialization versus the same model with only its four SwiGLU MLPs
    replaced. This is a preliminary transfer/safety screen, not a trained-model
    quality certification or permission to persist the candidate.
    """
    from tokenizers import Tokenizer
    from .config import V3Config

    cfg = V3Config()
    if not cfg.is_canonical:
        raise ValueError("direct donor graft evaluation requires corrected-spec-3")
    names = ("activation_aware", "weight_only", "random")
    if set(candidate_variants) != set(names):
        raise ValueError("direct graft evaluation requires activation, weight and random baselines")
    if first_document < 1 or first_document >= len(documents):
        raise ValueError("held-out document range is empty or invalid")
    for name in names:
        if set(candidate_variants[name]) != set(range(cfg.unique_blocks)):
            raise ValueError(f"{name} candidates do not cover all unique OneCore blocks")

    tokenizer = Tokenizer.from_file(str(tokenizer_path))
    heldout_documents = documents[first_document:]
    encoded = [tokenizer.encode(text, add_special_tokens=False) for text in heldout_documents]
    token_ids = [item.ids[:MAX_TOKENS] for item in encoded]
    lengths_all = [len(row) for row in token_ids]
    if any(length < 2 for length in lengths_all):
        raise ValueError("held-out OneCore text requires at least two tokens per document")

    def evaluate_one(name: str) -> dict[str, Any]:
        torch.manual_seed(seed)
        model = cfg.build_model().cpu().eval()
        transplant = None
        if name != "scratch":
            transplant = apply_donor_mlp_weights_in_memory(model, candidate_variants[name])

        block_stats = {
            index: {"calls": 0, "sum_sq": 0.0, "elements": 0, "finite": True}
            for index in range(cfg.unique_blocks)
        }
        handles = []

        def hook_for(index: int):
            def hook(_module: Any, _args: tuple[torch.Tensor, ...], output: torch.Tensor) -> None:
                stats = block_stats[index]
                stats["calls"] += 1
                values = output.detach().float()
                stats["finite"] = bool(stats["finite"] and torch.isfinite(values).all())
                stats["sum_sq"] += float(values.square().sum())
                stats["elements"] += int(values.numel())
            return hook

        for index, block in enumerate(model.blocks):
            handles.append(block.mlp.register_forward_hook(hook_for(index)))

        total_nll = 0.0
        total_tokens = 0
        logit_sum_sq = 0.0
        logit_elements = 0
        max_abs_logit = 0.0
        finite_logits = True
        batch_count = 0
        try:
            with torch.inference_mode():
                for start in range(0, len(token_ids), BATCH):
                    local = list(range(start, min(start + BATCH, len(token_ids))))
                    lengths = [lengths_all[index] for index in local]
                    width = max(lengths)
                    batch = torch.zeros((len(local), width), dtype=torch.long)
                    for row, local_index in enumerate(local):
                        batch[row, :lengths[row]] = torch.tensor(token_ids[local_index], dtype=torch.long)
                    inputs, targets = batch[:, :-1], batch[:, 1:]
                    valid = torch.arange(targets.shape[1]).unsqueeze(0) < (
                        torch.tensor(lengths, dtype=torch.long).unsqueeze(1) - 1
                    )
                    hidden = model.forward_hidden(inputs, causal=True)
                    logits = model.lm_head(hidden).float()
                    finite_logits = bool(finite_logits and torch.isfinite(logits).all())
                    per_token = F.cross_entropy(
                        logits.reshape(-1, cfg.vocab_size), targets.reshape(-1), reduction="none"
                    ).view_as(targets)
                    total_nll += float((per_token * valid).sum())
                    total_tokens += int(valid.sum())
                    selected = logits[valid]
                    if selected.numel():
                        logit_sum_sq += float(selected.square().sum())
                        logit_elements += int(selected.numel())
                        max_abs_logit = max(max_abs_logit, float(selected.abs().max()))
                    batch_count += 1
        finally:
            for handle in handles:
                handle.remove()

        if total_tokens < 1:
            raise RuntimeError("direct graft evaluation produced no held-out prediction tokens")
        mean_nll = total_nll / total_tokens
        return {
            "mean_next_token_nll": mean_nll,
            "perplexity": math.exp(min(mean_nll, 80.0)),
            "heldout_documents": len(heldout_documents),
            "heldout_prediction_tokens": total_tokens,
            "mean_logit_rms": math.sqrt(logit_sum_sq / max(1, logit_elements)),
            "max_abs_logit": max_abs_logit,
            "finite_logits": finite_logits,
            "mlp_output_rms_by_block": {
                str(index): math.sqrt(stats["sum_sq"] / max(1, stats["elements"]))
                for index, stats in block_stats.items()
            },
            "mlp_outputs_finite": all(bool(stats["finite"]) for stats in block_stats.values()),
            "mlp_hook_calls_by_block": {
                str(index): int(stats["calls"]) for index, stats in block_stats.items()
            },
            "expected_hook_calls_per_block": batch_count * cfg.recurrent_cycles,
            "graft_metadata": transplant,
        }

    results = {name: evaluate_one(name) for name in ("scratch",) + names}
    baseline = results["scratch"]
    comparisons = {}
    for name in names:
        candidate = results[name]
        ratios = {
            str(index): candidate["mlp_output_rms_by_block"][str(index)]
            / max(baseline["mlp_output_rms_by_block"][str(index)], 1e-12)
            for index in range(cfg.unique_blocks)
        }
        loss_ratio = candidate["mean_next_token_nll"] / max(baseline["mean_next_token_nll"], 1e-12)
        structural = (
            candidate["finite_logits"]
            and candidate["mlp_outputs_finite"]
            and all(
                calls == candidate["expected_hook_calls_per_block"]
                for calls in candidate["mlp_hook_calls_by_block"].values()
            )
            and all(0.25 <= value <= 4.0 for value in ratios.values())
        )
        comparisons[name] = {
            "relative_nll_change_vs_scratch": loss_ratio - 1.0,
            "mlp_output_rms_ratio_vs_scratch_by_block": ratios,
            "finite_and_bounded_activation_screen_passed": bool(structural),
            "five_percent_nll_non_degradation_screen_passed": bool(loss_ratio <= 1.05),
            "preliminary_screen_passed": bool(structural and loss_ratio <= 1.05),
        }

    return {
        "method": "direct_activation_pruned_donor_swiglu_copy_into_four_unique_onecore_blocks",
        "donor_layer_to_onecore_block": {str(index): layer for index, layer in enumerate(LAYERS)},
        "candidate_tensor_shapes": {
            "gate": [TARGET_HIDDEN, cfg.width],
            "up": [TARGET_HIDDEN, cfg.width],
            "down": [cfg.width, TARGET_HIDDEN],
        },
        "evaluation_source": {
            "repo_id": PROBE_REPO,
            "config": PROBE_CONFIG,
            "split": PROBE_SPLIT,
            "heldout_document_range": [first_document, len(documents)],
            "heldout_documents": len(heldout_documents),
            "raw_text_persisted": False,
            "used_for_graft_weight_fit_or_pruning": False,
        },
        "variants": results,
        "comparisons_to_scratch": comparisons,
        "preliminary_graft_screen_passed_all_variants": all(
            item["preliminary_screen_passed"] for item in comparisons.values()
        ),
        "whole_model_quality_gate_passed": False,
        "approved_for_checkpoint_promotion": False,
        "checkpoint_written": False,
        "canonical_onecore_weights_modified": False,
        "optimizer_updates": 0,
        "donor_logits_or_generated_text_used": False,
        "distillation": False,
    }

def run_decomposition(tokenizer_path: str | Path, expected_sha: str, *, candidate_output: str | Path | None = None, run_id: str = "", donor_repo: str | None = None) -> dict[str, Any]:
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
    api = HfApi(); active_donor_repo = donor_repo or DONOR_REPO; active_revision = DONOR_REVISION if active_donor_repo == DONOR_REPO else str(api.model_info(active_donor_repo).sha)
    if active_donor_repo == DONOR_REPO and str(api.model_info(active_donor_repo, revision=active_revision).sha) != DONOR_REVISION:
        raise ValueError("donor revision no longer matches pinned immutable revision")
    config_path = hf_hub_download(active_donor_repo,"config.json",revision=active_revision)
    weight_path = Path(hf_hub_download(active_donor_repo, "model.safetensors", revision=active_revision))
    if active_donor_repo == DONOR_REPO and (weight_path.stat().st_size!=DONOR_BYTES or sha256_file(weight_path)!=DONOR_SHA256):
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
    calibration_docs, selection_docs, heldout_docs=docs[:36],docs[36:48],docs[48:]
    donor_tokenizer=AutoTokenizer.from_pretrained(active_donor_repo,revision=active_revision,use_fast=True,trust_remote_code=False)
    model=AutoModel.from_pretrained(active_donor_repo,revision=active_revision,torch_dtype=torch.float32,
                                    low_cpu_mem_usage=True,use_safetensors=True,trust_remote_code=False,
                                    attn_implementation="eager").to("cpu")
    cal=_capture_inputs(model,donor_tokenizer,calibration_docs)
    selection=_capture_inputs(model,donor_tokenizer,selection_docs)
    held=_capture_inputs(model,donor_tokenizer,heldout_docs)
    rows=[]
    pruned_weights={}
    reconstructed_weights={}
    reconstruction_reports={}
    graft_variants={"activation_aware":{},"weight_only":{},"random":{}}
    with safe_open(str(weight_path),framework="pt",device="cpu") as f:
        for layer in LAYERS:
            p=f"model.layers.{layer}."
            gate=f.get_tensor(p+"mlp.gate_proj.weight").float()
            up=f.get_tensor(p+"mlp.up_proj.weight").float()
            down=f.get_tensor(p+"mlp.down_proj.weight").float()
            rows.append(_study_layer(layer,gate,up,down,cal[layer],held[layer]))
            reconstruction_report, reconstructed = fit_pruned_down_projection(
                gate,up,down,cal[layer],selection[layer],held[layer],
            )
            rows[-1]["down_projection_reconstruction"] = reconstruction_report
            reconstruction_reports[str(layer)] = reconstruction_report
            reconstructed_weights[LAYERS.index(layer)] = reconstructed
            activation=activation_scores(gate,up,down,cal[layer])
            weights=weight_scores(gate,up,down)
            random_generator=torch.Generator().manual_seed(20261201 + layer)
            selections={
                "activation_aware":select_neurons(activation,TARGET_HIDDEN),
                "weight_only":select_neurons(weights,TARGET_HIDDEN),
                "random":torch.randperm(gate.shape[0],generator=random_generator)[:TARGET_HIDDEN].sort().values,
            }
            for variant,keep in selections.items():
                graft_variants[variant][LAYERS.index(layer)]=(
                    gate[keep].contiguous(),up[keep].contiguous(),down[:,keep].contiguous()
                )
            pruned_weights[layer]=graft_variants["activation_aware"][LAYERS.index(layer)]
    del cal, selection, held
    import gc
    gc.collect()
    donor_word_inputs, donor_word_outputs, donor_pruned_outputs = _capture_donor_word_inputs(
        model,donor_tokenizer,docs,pruned_weights
    )
    del model
    gc.collect()
    training_request=json.loads(Path("onecore-ai/v3-training-request.json").read_text(encoding="utf-8"))
    scratch_seed=int(training_request["seed"])
    onecore_word_inputs, onecore_word_outputs=_capture_onecore_word_inputs(docs,tokenizer_path,scratch_seed)
    basis_alignment=_basis_alignment_study(donor_word_inputs,onecore_word_inputs,calibration_documents=48)
    shared_cycle_alignment=_shared_cycle_alignment_study(
        donor_word_inputs,donor_word_outputs,onecore_word_inputs,onecore_word_outputs,
        calibration_documents=48,
    )
    linear_map_report,candidate_weights_by_ratio=_fit_shared_linear_weight_maps(
        donor_word_inputs,donor_pruned_outputs,onecore_word_inputs,onecore_word_outputs,
        pruned_weights,map_fit_documents=36,selection_documents=12,
    )
    tokenwise_candidate_report=_evaluate_candidate_mlp_tokenwise(
        docs,tokenizer_path,scratch_seed,candidate_weights_by_ratio,
        first_document=36,selection_documents=12,
    )
    conjugate_map_report,conjugate_weights_by_ratio,inverse_maps_by_ratio=_fit_shared_conjugate_maps(
        donor_word_inputs,onecore_word_inputs,pruned_weights,
        map_fit_documents=36,selection_documents=12,
    )
    if conjugate_weights_by_ratio:
        conjugate_transfer_report=_evaluate_conjugate_candidates(
            docs,tokenizer_path,scratch_seed,donor_pruned_outputs,
            conjugate_weights_by_ratio,inverse_maps_by_ratio,
            first_document=36,selection_documents=12,
        )
    else:
        conjugate_transfer_report={
            "status":"not_evaluated_no_invertible_shared_map_for_all_blocks",
            "reason":"all ridge candidates were singular or ill-conditioned in at least one tied OneCore block",
            "candidate_weights_are_memory_only":True,
            "mlp_transfer_gate_passed_all_blocks":False,
            "whole_model_quality_gate_passed":False,
            "approved_for_grafting":False,
            "onecore_checkpoint_loaded_or_written":False,
            "onecore_weights_updated":False,
            "optimizer_updates":0,
        }
    direct_graft_report=_evaluate_direct_mlp_grafts(
        docs,tokenizer_path,scratch_seed,graft_variants,first_document=48,
    )
    calibrated_graft_report=_evaluate_calibrated_activation_graft(
        docs,tokenizer_path,scratch_seed,graft_variants["activation_aware"],
        first_document=36,selection_documents=12,
        probe_revision=data_revision,probe_document_set_sha256=sample_sha,
    )
    reconstructed_graft_report=_evaluate_calibrated_activation_graft(
        docs,tokenizer_path,scratch_seed,reconstructed_weights,first_document=36,
        selection_documents=12,candidate_output=candidate_output,run_id=run_id,
        probe_revision=data_revision,probe_document_set_sha256=sample_sha,
        calibration_metadata=reconstruction_reports,
        method="activation_pruned_donor_swiglu_with_ridge_reconstructed_down_projection_and_per_block_v3_rms_calibration",
    )
    del donor_word_inputs, donor_word_outputs, donor_pruned_outputs
    del onecore_word_inputs, onecore_word_outputs, candidate_weights_by_ratio, pruned_weights, reconstructed_weights
    del conjugate_weights_by_ratio, inverse_maps_by_ratio, graft_variants
    gc.collect()
    return {
        "format_version":6,"status":"completed_real_weight_decomposition",
        "donor":{"repo_id":active_donor_repo,"revision":active_revision,"weight_bytes":DONOR_BYTES,"weight_sha256":DONOR_SHA256,
                 "architecture":donor_cfg},
        "probe_data":{"repo_id":PROBE_REPO,"config":PROBE_CONFIG,"split":PROBE_SPLIT,"revision":data_revision,
                      "documents":DOCS,"calibration_documents":36,"selection_documents":12,"heldout_documents":48,
                      "ridge_map_fit_documents":36,"ridge_map_selection_documents":12,"ridge_final_heldout_documents":48,
                      "max_tokens_per_document":MAX_TOKENS,"ordered_document_hash_sha256":sample_sha,"raw_text_saved":False},
        "onecore_target":{"architecture_version":cfg.architecture_version,"config_sha256":cfg.fingerprint,
                          "trainable_parameters":86152897,"text_vocab_size":32000,"unified_vocab_size":33048,
                          "target_swiglu_width":TARGET_HIDDEN,"tokenizer_sha256":expected_sha},
        "selected_layers":rows,
        "activation_pruned_down_projection_reconstruction":reconstruction_reports,
        "residual_basis_alignment":basis_alignment,
        "shared_cycle_input_output_alignment":shared_cycle_alignment,
        "shared_linear_weight_mapping":linear_map_report,
        "tokenwise_candidate_mlp_evaluation":tokenwise_candidate_report,
        "conjugate_coordinate_map":conjugate_map_report,
        "conjugate_weight_transfer_evaluation":conjugate_transfer_report,
        "direct_mlp_graft_evaluation":direct_graft_report,
        "calibrated_direct_mlp_graft_evaluation":calibrated_graft_report,
        "reconstructed_down_projection_graft_evaluation":reconstructed_graft_report,
        "compatibility":{"donor_attention_heads":16,"onecore_attention_heads":8,
                         "donor_kv_heads":8,"onecore_kv_heads":8,"donor_uses_rope":True,
                         "onecore_uses_learned_absolute_positions":True,"donor_qk_norm":True,
                         "onecore_qk_norm":False,"raw_attention_transfer_allowed":False,
                         "raw_embedding_id_transfer_allowed":False,"only_swiglu_mlp_studied":True},
        "controls":{"hidden_activations_only":True,"donor_logits_read":False,"generated_text":False,
                    "distillation":False,"synthetic_training_data":False,"onecore_model_instantiated":True,"scratch_onecore_model_instantiated":True,
                    "onecore_checkpoint_loaded_or_written":False,"onecore_weights_modified":False,
                    "optimizer_updates":0,"tokenizer_or_corpus_modified":False,"donor_weights_saved":False,
                    "validation_or_test_rows_used":0},
        "decision":"research_only_no_checkpoint_promotion; V3 SwiGLU candidates are decomposed and evaluated in memory against pinned donor MLP outputs and OneCore corrected-spec-3 held-out Arabic TRAIN documents; no canonical checkpoint or optimizer state is modified",
    }

def main(argv=None):
    parser=argparse.ArgumentParser(description="Donor MLP decomposition and validated experimental candidate export")
    parser.add_argument("--v3-tokenizer",required=True); parser.add_argument("--v3-tokenizer-sha256",required=True)
    parser.add_argument("--output",required=True)
    parser.add_argument("--candidate-output")
    parser.add_argument("--run-id",default="manual-decomposition"); parser.add_argument("--auto-discover-donor",action="store_true"); parser.add_argument("--donor-repo",default=None)
    args=parser.parse_args(argv); from onecore.v3.donor_discovery import discover_hf_swiglu_donors, rank_donor_candidates; donor_repo=rank_donor_candidates(discover_hf_swiglu_donors())[0]["model_id"] if args.auto_discover_donor else args.donor_repo
    report=run_decomposition(
        args.v3_tokenizer,args.v3_tokenizer_sha256,
        candidate_output=args.candidate_output,run_id=args.run_id,**({"donor_repo":donor_repo} if donor_repo is not None else {}),
    )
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
