"""Deterministic staged donor-candidate selection and guarded composition for OneCore V3."""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import math
import random
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import torch
import torch.nn.functional as F
from scipy import stats
from tokenizers import Tokenizer

from .candidate import (
    apply_calibrated_mlp_candidate,
    load_calibrated_mlp_candidate,
    save_calibrated_mlp_candidate,
)
from .config import V3Config
from .donor_weight_decomposition import (
    BATCH,
    DOCS,
    LAYERS,
    MAX_TOKENS,
    PROBE_CONFIG,
    PROBE_REPO,
    PROBE_SPLIT,
    _probe_documents,
)
from .tokenizer import sha256_file

ALPHA_GRID = (0.01, 0.02, 0.03, 0.04)
FAMILYWISE_ALPHA = 0.05
MINIMUM_MEAN_GAIN = 1e-4
MIN_GUARD_DOCUMENTS_PER_GROUP = 6
GUARD_MAX_MEAN_REGRESSION = 0.0
CYCLE_DOCUMENTS = 96


def _finite_vector(values: Sequence[float], name: str) -> np.ndarray:
    result = np.asarray(values, dtype=np.float64)
    if result.ndim != 1 or result.size < 4 or not np.isfinite(result).all():
        raise ValueError(f"{name} must contain at least four finite per-document scores")
    return result


def paired_improvement_evidence(
    baseline_scores: Sequence[float],
    candidate_scores: Sequence[float],
    *,
    comparisons: int = 1,
    alpha: float = FAMILYWISE_ALPHA,
    minimum_mean_gain: float = MINIMUM_MEAN_GAIN,
) -> dict[str, Any]:
    """One-sided paired t evidence with Bonferroni correction and a gain floor."""
    baseline = _finite_vector(baseline_scores, "baseline_scores")
    candidate = _finite_vector(candidate_scores, "candidate_scores")
    if baseline.shape != candidate.shape:
        raise ValueError("paired baseline/candidate score counts must match")
    if isinstance(comparisons, bool) or not isinstance(comparisons, int) or comparisons < 1:
        raise ValueError("comparisons must be a positive integer")
    if not 0.0 < alpha < 1.0 or not math.isfinite(minimum_mean_gain) or minimum_mean_gain < 0:
        raise ValueError("alpha or minimum_mean_gain is invalid")
    gains = baseline - candidate
    n = int(gains.size)
    mean_gain = float(gains.mean())
    standard_error = float(gains.std(ddof=1) / math.sqrt(n))
    single_alpha = alpha / comparisons
    if standard_error <= 1e-15:
        p_value = 0.0 if mean_gain > minimum_mean_gain else 1.0
        lower_bound = mean_gain
    else:
        statistic = (mean_gain - minimum_mean_gain) / standard_error
        p_value = float(stats.t.sf(statistic, df=n - 1))
        critical = float(stats.t.ppf(1.0 - single_alpha, df=n - 1))
        lower_bound = mean_gain - critical * standard_error
    adjusted = min(1.0, p_value * comparisons)
    return {
        "documents": n,
        "mean_nll_gain": mean_gain,
        "median_nll_gain": float(np.median(gains)),
        "gain_standard_error": standard_error,
        "one_sided_p_value": p_value,
        "bonferroni_adjusted_p_value": adjusted,
        "familywise_alpha": alpha,
        "comparisons": comparisons,
        "one_sided_lower_confidence_bound": float(lower_bound),
        "minimum_mean_gain": minimum_mean_gain,
        "passed": bool(adjusted <= alpha and lower_bound > minimum_mean_gain),
    }


def paired_non_regression_evidence(
    baseline_scores: Sequence[float],
    candidate_scores: Sequence[float],
    *,
    comparisons: int = 1,
    alpha: float = FAMILYWISE_ALPHA,
    maximum_mean_regression: float = GUARD_MAX_MEAN_REGRESSION,
) -> dict[str, Any]:
    """Require the corrected one-sided upper bound on paired NLL regression to pass."""
    baseline = _finite_vector(baseline_scores, "baseline_scores")
    candidate = _finite_vector(candidate_scores, "candidate_scores")
    if baseline.shape != candidate.shape:
        raise ValueError("paired baseline/candidate score counts must match")
    if isinstance(comparisons, bool) or not isinstance(comparisons, int) or comparisons < 1:
        raise ValueError("comparisons must be a positive integer")
    if not 0.0 < alpha < 1.0 or not math.isfinite(maximum_mean_regression):
        raise ValueError("alpha or maximum_mean_regression is invalid")
    changes = candidate - baseline
    n = int(changes.size)
    mean_change = float(changes.mean())
    standard_error = float(changes.std(ddof=1) / math.sqrt(n))
    single_alpha = alpha / comparisons
    critical = float(stats.t.ppf(1.0 - single_alpha, df=n - 1))
    upper_bound = mean_change + critical * standard_error
    if standard_error <= 1e-15:
        upper_bound = mean_change
    regressions = int(np.count_nonzero(changes > maximum_mean_regression))
    return {
        "documents": n,
        "mean_nll_change": mean_change,
        "median_nll_change": float(np.median(changes)),
        "regression_standard_error": standard_error,
        "one_sided_upper_confidence_bound": float(upper_bound),
        "maximum_mean_regression": maximum_mean_regression,
        "regression_documents": regressions,
        "regression_fraction": regressions / n,
        "familywise_alpha": alpha,
        "comparisons": comparisons,
        "passed": bool(upper_bound <= maximum_mean_regression),
    }


def _blend_weights(
    baseline: Mapping[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]],
    donor: Mapping[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]],
    alpha_by_block: Mapping[int, float],
) -> dict[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]]:
    if set(baseline) != set(range(4)) or set(donor) != set(range(4)):
        raise ValueError("donor cycle requires exactly four corrected-spec-3 MLP blocks")
    result = {}
    for block in range(4):
        alpha = float(alpha_by_block.get(block, 0.0))
        if not math.isfinite(alpha) or not 0.0 <= alpha <= 1.0:
            raise ValueError(f"invalid donor blend coefficient for block {block}")
        result[block] = tuple(
            (
                base.detach().cpu().float()
                + alpha * (candidate.detach().cpu().float() - base.detach().cpu().float())
            ).contiguous()
            for base, candidate in zip(baseline[block], donor[block], strict=True)
        )
    return result


def _baseline_mlp_weights(
    config: V3Config, seed: int
) -> dict[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]]:
    torch.manual_seed(seed)
    model = config.build_model().cpu()
    result = {
        block: (
            model.blocks[block].mlp.gate.weight.detach().cpu().float().clone(),
            model.blocks[block].mlp.up.weight.detach().cpu().float().clone(),
            model.blocks[block].mlp.down.weight.detach().cpu().float().clone(),
        )
        for block in range(config.unique_blocks)
    }
    del model
    gc.collect()
    return result


def _evaluate_per_document_nll(
    documents: Sequence[str],
    *,
    tokenizer: Tokenizer,
    config: V3Config,
    seed: int,
    weights: Mapping[int, tuple[torch.Tensor, torch.Tensor, torch.Tensor]] | None,
) -> list[float]:
    if len(documents) < 4:
        raise ValueError("each donor-cycle partition must contain at least four documents")
    encoded = [tokenizer.encode(text, add_special_tokens=False).ids[:MAX_TOKENS] for text in documents]
    if any(len(ids) < 2 for ids in encoded):
        raise ValueError("donor-cycle probe has an empty or one-token document")
    torch.manual_seed(seed)
    model = config.build_model().cpu().eval()
    if weights is not None:
        apply_calibrated_mlp_candidate(model, weights)
    scores: list[float] = []
    try:
        with torch.inference_mode():
            for start in range(0, len(encoded), BATCH):
                local = encoded[start : start + BATCH]
                lengths = [len(ids) for ids in local]
                batch = torch.zeros((len(local), max(lengths)), dtype=torch.long)
                for row, ids in enumerate(local):
                    batch[row, : len(ids)] = torch.tensor(ids, dtype=torch.long)
                inputs, targets = batch[:, :-1], batch[:, 1:]
                hidden = model.forward_hidden(inputs, causal=True)
                logits = model.lm_head(hidden).float()
                token_losses = F.cross_entropy(
                    logits.reshape(-1, config.vocab_size),
                    targets.reshape(-1),
                    reduction="none",
                ).view_as(targets)
                for row, length in enumerate(lengths):
                    scores.append(float(token_losses[row, : length - 1].mean()))
        if len(scores) != len(documents) or not np.isfinite(np.asarray(scores)).all():
            raise RuntimeError("OneCore donor-cycle evaluation returned missing or non-finite document NLL")
        return scores
    finally:
        del model
        gc.collect()


def _write_report(path: str | Path, report: dict[str, Any]) -> None:
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".partial")
    temporary.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    temporary.replace(target)


def run_donor_cycle(
    *,
    candidate_path: str | Path,
    expected_candidate_sha256: str,
    tokenizer_path: str | Path,
    expected_tokenizer_sha256: str,
    candidate_output: str | Path,
    report_output: str | Path,
    run_id: str,
) -> dict[str, Any]:
    """Scan, independently confirm, compose and guard one donor-derived MLP candidate."""
    from .donor_weight_decomposition import _probe_manifest_sha256

    candidate_path = Path(candidate_path).resolve()
    tokenizer_path = Path(tokenizer_path).resolve()
    candidate_output = Path(candidate_output).resolve()
    if candidate_output.exists():
        raise FileExistsError(f"refusing to overwrite automatic donor-cycle candidate: {candidate_output}")
    if not candidate_path.is_file() or sha256_file(candidate_path) != expected_candidate_sha256:
        raise ValueError("source donor candidate is missing or its SHA-256 does not match")
    if not tokenizer_path.is_file() or sha256_file(tokenizer_path) != expected_tokenizer_sha256:
        raise ValueError("donor-cycle tokenizer is missing or its SHA-256 does not match")
    config = V3Config()
    if not config.is_canonical:
        raise ValueError("automatic donor-cycle selection requires canonical corrected-spec-3")
    if not run_id or not str(run_id).strip():
        raise ValueError("donor-cycle run_id must be non-empty")

    donor_weights, source_metadata = load_calibrated_mlp_candidate(
        candidate_path,
        expected_candidate_sha256=expected_candidate_sha256,
        config=config,
        expected_tokenizer_sha256=expected_tokenizer_sha256,
    )
    request_path = Path(__file__).resolve().parents[3] / "v3-training-request.json"
    request = json.loads(request_path.read_text(encoding="utf-8"))
    seed = request.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("canonical training seed is invalid")
    torch.set_num_threads(4)
    try:
        torch.set_num_interop_threads(1)
    except RuntimeError:
        pass

    # Decomposition used the first 96 docs. This cycle consumes the next 96
    # unique TRAIN docs, with no fit/selection overlap or persisted raw text.
    all_documents, _all_hash, revision = _probe_documents(DOCS + CYCLE_DOCUMENTS)
    if revision != source_metadata["probe"]["revision"]:
        raise ValueError("automatic cycle probe revision differs from the decomposed candidate revision")
    cycle_documents = all_documents[DOCS : DOCS + CYCLE_DOCUMENTS]
    if len(cycle_documents) != CYCLE_DOCUMENTS:
        raise RuntimeError("the pinned Arabic TRAIN stream did not yield the full disjoint donor-cycle sample")
    cycle_hash = _probe_manifest_sha256(cycle_documents)
    tokenizer = Tokenizer.from_file(str(tokenizer_path))
    token_lengths = [
        len(tokenizer.encode(text, add_special_tokens=False).ids[:MAX_TOKENS])
        for text in cycle_documents
    ]
    scan_docs = cycle_documents[0:24]
    confirm_docs = cycle_documents[24:48]
    compose_docs = cycle_documents[48:72]
    guard_docs = cycle_documents[72:96]
    baseline_weights = _baseline_mlp_weights(config, seed)
    scan_base = _evaluate_per_document_nll(
        scan_docs, tokenizer=tokenizer, config=config, seed=seed, weights=None
    )

    scan_rows: list[dict[str, Any]] = []
    scan_winners: dict[int, dict[str, Any]] = {}
    for block in range(config.unique_blocks):
        for alpha in ALPHA_GRID:
            trial_weights = _blend_weights(baseline_weights, donor_weights, {block: alpha})
            scores = _evaluate_per_document_nll(
                scan_docs, tokenizer=tokenizer, config=config, seed=seed, weights=trial_weights
            )
            evidence = paired_improvement_evidence(
                scan_base, scores, comparisons=config.unique_blocks * len(ALPHA_GRID)
            )
            row = {"block": block, "donor_layer": LAYERS[block], "alpha": alpha, **evidence}
            scan_rows.append(row)
            if evidence["passed"]:
                previous = scan_winners.get(block)
                if previous is None or evidence["one_sided_lower_confidence_bound"] > previous["one_sided_lower_confidence_bound"]:
                    scan_winners[block] = row

    report: dict[str, Any] = {
        "format_version": 1,
        "cycle_kind": "sham_inspired_paired_scan_confirm_compose_guard",
        "status": "blocked",
        "run_id": str(run_id),
        "source_candidate_sha256": expected_candidate_sha256,
        "source_candidate_method": source_metadata.get("method"),
        "donor": source_metadata["donor"],
        "probe": {
            "repo_id": PROBE_REPO,
            "config": PROBE_CONFIG,
            "split": PROBE_SPLIT,
            "revision": revision,
            "documents": CYCLE_DOCUMENTS,
            "ordered_document_set_sha256": cycle_hash,
            "reused_original_decomposition_documents": False,
            "raw_text_saved": False,
        },
        "scan": {
            "alpha_grid": list(ALPHA_GRID),
            "comparisons": len(scan_rows),
            "familywise_alpha": FAMILYWISE_ALPHA,
            "candidate_rows": scan_rows,
            "selected_winners": {str(k): v for k, v in scan_winners.items()},
        },
        "confirmation": {"status": "not_run", "confirmed_winners": {}},
        "composition": {"status": "not_run"},
        "guard": {"status": "not_run", "groups": {}},
        "candidate_exported": False,
        "whole_model_quality_gate_passed": False,
        "quality_certified": False,
        "approved_for_training": False,
        "canonical_checkpoint_modified": False,
        "optimizer_updates": 0,
    }
    if not scan_winners:
        _write_report(report_output, report)
        return report

    confirm_base = _evaluate_per_document_nll(
        confirm_docs, tokenizer=tokenizer, config=config, seed=seed, weights=None
    )
    confirmed: dict[int, dict[str, Any]] = {}
    confirmation_rows = {}
    for block, winner in sorted(scan_winners.items()):
        trial_weights = _blend_weights(
            baseline_weights, donor_weights, {block: float(winner["alpha"])}
        )
        scores = _evaluate_per_document_nll(
            confirm_docs, tokenizer=tokenizer, config=config, seed=seed, weights=trial_weights
        )
        evidence = paired_improvement_evidence(
            confirm_base, scores, comparisons=len(scan_winners)
        )
        confirmation_rows[str(block)] = {
            "donor_layer": LAYERS[block],
            "alpha": winner["alpha"],
            **evidence,
        }
        if evidence["passed"]:
            confirmed[block] = winner
    report["confirmation"] = {
        "status": "passed" if confirmed else "blocked",
        "fresh_documents": len(confirm_docs),
        "comparisons": len(scan_winners),
        "confirmed_winners": confirmation_rows,
        "used_for_alpha_fit": False,
        "used_for_scan_selection": False,
    }
    if not confirmed:
        _write_report(report_output, report)
        return report

    chosen = {block: float(row["alpha"]) for block, row in confirmed.items()}
    composed_weights = _blend_weights(baseline_weights, donor_weights, chosen)
    compose_base = _evaluate_per_document_nll(
        compose_docs, tokenizer=tokenizer, config=config, seed=seed, weights=None
    )
    compose_scores = _evaluate_per_document_nll(
        compose_docs, tokenizer=tokenizer, config=config, seed=seed, weights=composed_weights
    )
    compose_evidence = paired_improvement_evidence(compose_base, compose_scores, comparisons=1)
    report["composition"] = {
        "status": "passed" if compose_evidence["passed"] else "blocked",
        "fresh_documents": len(compose_docs),
        "selected_alpha_by_block": {str(k): v for k, v in chosen.items()},
        "paired_baseline_vs_composed": compose_evidence,
        "used_for_scan_or_confirmation": False,
    }
    if not compose_evidence["passed"]:
        _write_report(report_output, report)
        return report

    guard_base = _evaluate_per_document_nll(
        guard_docs, tokenizer=tokenizer, config=config, seed=seed, weights=None
    )
    guard_scores = _evaluate_per_document_nll(
        guard_docs, tokenizer=tokenizer, config=config, seed=seed, weights=composed_weights
    )
    guard_order = sorted(range(len(guard_docs)), key=lambda index: token_lengths[72 + index])
    guard_groups = {
        "short": guard_order[:8],
        "medium": guard_order[8:16],
        "long": guard_order[16:24],
    }
    guard_reports = {}
    guard_passed = True
    for name, indexes in guard_groups.items():
        if len(indexes) < MIN_GUARD_DOCUMENTS_PER_GROUP:
            raise ValueError(f"guard group {name} contains fewer than {MIN_GUARD_DOCUMENTS_PER_GROUP} documents")
        evidence = paired_non_regression_evidence(
            [guard_base[i] for i in indexes],
            [guard_scores[i] for i in indexes],
            comparisons=len(guard_groups),
        )
        guard_reports[name] = {
            "documents": len(indexes),
            "token_length_min": min(token_lengths[72 + i] for i in indexes),
            "token_length_max": max(token_lengths[72 + i] for i in indexes),
            **evidence,
        }
        guard_passed = guard_passed and bool(evidence["passed"])
    report["guard"] = {
        "status": "passed" if guard_passed else "blocked",
        "fresh_documents": len(guard_docs),
        "grouping": "short/medium/long by tokenized document length",
        "groups": guard_reports,
        "familywise_alpha": FAMILYWISE_ALPHA,
        "used_for_scan_or_alpha_selection": False,
    }
    if not guard_passed:
        _write_report(report_output, report)
        return report

    # Persist a passed cycle status before serializing the evidence into the
    # candidate metadata; it must not retain the earlier pending/blocked state.
    report["status"] = "passed"
    report["candidate_exported"] = True
    evaluation = dict(source_metadata["evaluation"])
    evaluation.update({
        "preliminary_graft_screen_passed": True,
        "finite_and_bounded_activation_screen_passed": True,
        "five_percent_nll_non_degradation_screen_passed": True,
        "donor_mlp_reconstruction_screen_passed": True,
        "automatic_donor_cycle": report,
        "whole_model_quality_gate_passed": False,
    })
    exported = save_calibrated_mlp_candidate(
        candidate_output,
        weights=composed_weights,
        config=config,
        tokenizer_sha256=expected_tokenizer_sha256,
        donor_repo_id=source_metadata["donor"]["repo_id"],
        donor_revision=source_metadata["donor"]["revision"],
        donor_weight_sha256=source_metadata["donor"]["weight_sha256"],
        donor_layers=tuple(source_metadata["donor"]["selected_layers"]),
        probe_repo_id=source_metadata["probe"]["repo_id"],
        probe_config=source_metadata["probe"]["config"],
        probe_split=source_metadata["probe"]["split"],
        probe_revision=source_metadata["probe"]["revision"],
        probe_document_set_sha256=source_metadata["probe"]["ordered_document_set_sha256"],
        run_id=str(run_id),
        method="donor_swiglu_pruned_reconstructed_rms_calibrated_then_paired_scan_confirm_compose_and_group_guard",
        calibration=source_metadata["calibration"],
        heldout=source_metadata["heldout_evaluation"],
        evaluation=evaluation,
    )
    report["status"] = "passed"
    report["candidate_exported"] = True
    report["candidate_artifact"] = exported
    _write_report(report_output, report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Automatic paired donor candidate scan, confirmation, composition and guard"
    )
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--candidate-sha256", required=True)
    parser.add_argument("--tokenizer", required=True)
    parser.add_argument("--tokenizer-sha256", required=True)
    parser.add_argument("--candidate-output", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args(argv)
    report = run_donor_cycle(
        candidate_path=args.candidate,
        expected_candidate_sha256=args.candidate_sha256,
        tokenizer_path=args.tokenizer,
        expected_tokenizer_sha256=args.tokenizer_sha256,
        candidate_output=args.candidate_output,
        report_output=args.report,
        run_id=args.run_id,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))
    if report["status"] != "passed" or report["candidate_exported"] is not True:
        raise SystemExit("automatic donor cycle did not pass every independent stage")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
