"""Authorization-gated official training launcher for ``AdamJointTrainer``.

Enforces dual authorization before constructing the trainer or running any
optimizer update:
1. CLI flag ``--approve-training`` must be provided.
2. Environment variable ``ADAM_TRAINING_AUTHORIZED`` must equal ``"yes"``.

Automatically resumes from ``--resume`` (when specified) or from the latest
``adam-step-*.pt`` checkpoint found in ``--checkpoint-dir`` or
``/kaggle/input/adam-model-training/``. Writes ``adam_training_report.json``
atomically with ``checkpoint_sha256`` and full ``lineage`` metadata.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

AUTH_ENV_VAR = "ADAM_TRAINING_AUTHORIZED"
AUTH_ENV_VALUE = "yes"
DEFAULT_KAGGLE_INPUT_DIR = Path("/kaggle/input/adam-model-training/")
DEFAULT_CHECKPOINT_DIR = Path("checkpoints")
REPORT_FILENAME = "adam_training_report.json"
CHECKPOINT_GLOB = "adam-step-*.pt"
_STEP_PATTERN = re.compile(r"^adam-step-(\d+)\.pt$")


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute the lowercase hexadecimal SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def atomic_write_text(target: Path, text: str, encoding: str = "utf-8") -> None:
    """Atomically write UTF-8 text to ``target`` via a sibling temporary file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode(encoding))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def verify_training_authorization(approve_training: bool) -> dict[str, Any]:
    """Fail closed unless both ``--approve-training`` and env var are set."""
    env_value = os.environ.get(AUTH_ENV_VAR)
    missing: list[str] = []
    if not approve_training:
        missing.append("--approve-training CLI flag")
    if env_value != AUTH_ENV_VALUE:
        missing.append(f"{AUTH_ENV_VAR}={AUTH_ENV_VALUE}")
    if missing:
        raise PermissionError(
            "Adam training is locked. Missing required authorization: "
            + " and ".join(missing)
            + "."
        )
    return {
        "approve_training_flag": True,
        "env_var": AUTH_ENV_VAR,
        "env_value": env_value,
        "verified_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def _extract_step_number(path: Path) -> int:
    """Extract numeric step from ``adam-step-<N>.pt`` filenames."""
    match = _STEP_PATTERN.match(path.name)
    if match:
        return int(match.group(1))
    return -1


def find_latest_checkpoint(search_dir: Path) -> Path | None:
    """Return the newest ``adam-step-*.pt`` file in ``search_dir``, if any."""
    if not search_dir.is_dir():
        return None
    candidates = [p for p in search_dir.glob(CHECKPOINT_GLOB) if p.is_file()]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (_extract_step_number(p), p.stat().st_mtime))
    return candidates[-1]


def resolve_resume_checkpoint(
    resume_arg: Path | None,
    checkpoint_dir: Path,
    kaggle_input_dir: Path = DEFAULT_KAGGLE_INPUT_DIR,
) -> Path | None:
    """Resolve resume checkpoint in priority order.

    1. Explicit ``--resume`` path (raises if missing).
    2. Latest ``adam-step-*.pt`` inside ``checkpoint_dir``.
    3. Latest ``adam-step-*.pt`` inside ``/kaggle/input/adam-model-training/``.
    """
    if resume_arg is not None:
        if not resume_arg.is_file():
            raise FileNotFoundError(f"Explicit --resume checkpoint not found: {resume_arg}")
        return resume_arg
    for directory in (checkpoint_dir, kaggle_input_dir):
        found = find_latest_checkpoint(directory)
        if found is not None:
            return found
    return None


def _filter_kwargs_for_callable(func: Any, candidates: dict[str, Any]) -> dict[str, Any]:
    """Pass only keyword arguments accepted by ``func`` (unless it has **kwargs)."""
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return candidates
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return candidates
    return {k: v for k, v in candidates.items() if k in params}


def _load_training_symbols() -> tuple[Any, Any, Any, Any]:
    """Import ``AdamJointTrainer`` and companion classes from the Adam bundle."""
    try:
        from adam import AdamConfig, AdamModel, AdamTokenizer
        from training import AdamJointTrainer
    except ImportError as exc:
        raise ImportError(
            "Unable to import AdamJointTrainer and Adam modules. Ensure the unified "
            "adam.py and training.py modules are available on PYTHONPATH."
        ) from exc
    return AdamConfig, AdamModel, AdamTokenizer, AdamJointTrainer


def _extract_lineage_dict(
    trainer: Any,
    *,
    manifest_path: Path,
    manifest_sha256: str | None,
    tokenizer_path: Path,
    tokenizer_sha256: str | None,
    resumed_from: Path | None,
    resumed_from_sha256: str | None,
    checkpoint_dir: Path,
    checkpoint_path: Path | None,
    checkpoint_sha256: str | None,
    start_step: int | None,
    final_step: int | None,
    authorization: dict[str, Any],
) -> dict[str, Any]:
    """Assemble full lineage metadata combining launcher and trainer fields."""
    trainer_lineage = getattr(trainer, "lineage", None)
    base_lineage: dict[str, Any] = {}
    if isinstance(trainer_lineage, dict):
        base_lineage.update(trainer_lineage)
    elif trainer_lineage is not None:
        base_lineage["trainer_lineage"] = str(trainer_lineage)

    base_lineage.update(
        {
            "model": "Adam",
            "run_id": getattr(trainer, "run_id", None),
            "session": getattr(trainer, "session", None),
            "parent_checkpoint_sha256": getattr(trainer, "parent_checkpoint_sha256", None),
            "manifest_path": str(manifest_path),
            "manifest_sha256": manifest_sha256,
            "tokenizer_path": str(tokenizer_path),
            "tokenizer_sha256": tokenizer_sha256,
            "resumed_from": str(resumed_from) if resumed_from is not None else None,
            "resumed_from_sha256": resumed_from_sha256,
            "checkpoint_dir": str(checkpoint_dir),
            "checkpoint_path": str(checkpoint_path) if checkpoint_path is not None else None,
            "checkpoint_sha256": checkpoint_sha256,
            "start_step": start_step,
            "final_step": final_step,
            "authorization": authorization,
        }
    )
    return base_lineage


def _held_out(trainer: Any, loader_class: Any, manifest: Any, tokenizer: Any, cfg: Any, batches: int):
    """A function giving the held-out loss per family, or None when it cannot be read (never stops training)."""
    def read() -> dict[str, float] | None:
        if batches < 1 or not hasattr(trainer, "evaluate"):
            return None
        loader = None
        try:
            loader = loader_class(manifest, tokenizer, cfg, split="validation", shuffle=False)
            return trainer.evaluate(loader, batches)
        except Exception as exc:  # noqa: BLE001
            print(f"[ADAM][VALIDATION] skipped: {type(exc).__name__}: {str(exc)[:200]}", flush=True)
            return None
        finally:
            if loader is not None and hasattr(loader, "close"):
                loader.close()
    return read


def run_training(args: argparse.Namespace) -> dict[str, Any]:
    """Verify authorization, resume if possible, train via ``AdamJointTrainer``, and report."""
    authorization = verify_training_authorization(bool(args.approve_training))

    checkpoint_dir: Path = args.checkpoint_dir
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    report_path: Path = args.report_path or (checkpoint_dir / REPORT_FILENAME)

    manifest_path: Path = args.manifest
    tokenizer_path: Path = args.tokenizer
    manifest_sha256 = sha256_file(manifest_path) if manifest_path.is_file() else None
    tokenizer_sha256 = sha256_file(tokenizer_path) if tokenizer_path.is_file() else None

    resumed_from = resolve_resume_checkpoint(
        resume_arg=args.resume,
        checkpoint_dir=checkpoint_dir,
        kaggle_input_dir=args.kaggle_input_dir,
    )
    resumed_from_sha256 = sha256_file(resumed_from) if resumed_from is not None else None

    AdamConfig, AdamModel, AdamTokenizer, AdamJointTrainer = _load_training_symbols()

    cfg = AdamConfig()
    tokenizer = (
        AdamTokenizer.from_file(tokenizer_path)
        if hasattr(AdamTokenizer, "from_file")
        else AdamTokenizer(tokenizer_path)
    )
    model = AdamModel(cfg)
    from training import AdamManifest, AdamMultiFamilyLoader
    manifest = AdamManifest(manifest_path)
    loader = AdamMultiFamilyLoader(manifest, tokenizer, cfg)
    trainer_candidates: dict[str, Any] = {
        "model": model,
        "config": cfg,
        "tokenizer": tokenizer,
        "manifest_path": manifest_path,
        "checkpoint_dir": checkpoint_dir,
        "learning_rate": args.lr,
        "lr": args.lr,
        "batch_size": args.batch_size,
        "max_steps": args.steps,
        "steps": args.steps,
        "save_every": args.save_every,
        "device": args.device,
        "resume_from": resumed_from,
        "resume": resumed_from,
        "owner_approved": True,
        "approve_training": True,
        "authorized": True,
        "manifest": manifest,
        "explicit_owner_approval": True,
    }
    trainer_kwargs = _filter_kwargs_for_callable(AdamJointTrainer, trainer_candidates)
    trainer = AdamJointTrainer(**trainer_kwargs)

    def _trainer_step() -> int | None:
        for attr in ("global_step", "step"):
            value = getattr(trainer, attr, None)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        return None

    start_step: int | None = _trainer_step()
    if resumed_from is not None and hasattr(trainer, "resume"):
        try:
            load_result = trainer.resume(resumed_from, loader)
        except ValueError as exc:
            # A changed corpus or tokenizer is refused for an exact resume; the trained weights are still ours and are kept (before: the session died and
            # the next one started from nothing).
            if not ("manifest_sha256 mismatch" in str(exc) or "tokenizer_sha256 mismatch" in str(exc)) or not hasattr(trainer, "load_weights_only"):
                raise
            print(f"[ADAM][RESUME] {exc}: loading the weights only", flush=True)
            load_result = {"step": trainer.load_weights_only(resumed_from)}
        reported = None
        if isinstance(load_result, dict):
            for key in ("global_step", "step"):
                value = load_result.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    reported = value
                    break
        start_step = reported if reported is not None else (_trainer_step() if _trainer_step() is not None else _extract_step_number(resumed_from))

    validation = _held_out(trainer, AdamMultiFamilyLoader, manifest, tokenizer, cfg, int(args.eval_batches))
    report_validation = {"before": validation()}

    train_metrics: Any = None
    if hasattr(trainer, "train"):
        train_kwargs = _filter_kwargs_for_callable(
            trainer.train,
            {
                "steps": args.steps,
                "max_steps": args.steps,
                "save_every": args.save_every,
                "checkpoint_dir": checkpoint_dir,
                "resume_from": resumed_from,
            },
        )
        train_metrics = trainer.train(**train_kwargs)
    elif hasattr(trainer, "train_steps"):
        limit = {"max_seconds": float(args.max_seconds)} if args.max_seconds else {}
        train_metrics = trainer.train_steps(loader, int(args.steps), checkpoint_dir=checkpoint_dir, checkpoint_every=int(args.save_every), batch_size=int(args.batch_size), **limit)
    else:
        raise AttributeError("AdamJointTrainer does not expose a train() method.")

    report_validation["after"] = validation()
    print(f"[ADAM][VALIDATION] {json.dumps(report_validation)}", flush=True)

    final_step: int | None = _trainer_step()
    if final_step is None and isinstance(train_metrics, dict) and "step" in train_metrics:
        final_step = int(train_metrics["step"])

    checkpoint_path: Path | None = None
    if hasattr(trainer, "save_checkpoint"):
        saved = trainer.save_checkpoint(checkpoint_dir)
        if isinstance(saved, (str, Path)):
            checkpoint_path = Path(saved)
    if checkpoint_path is None or not checkpoint_path.is_file():
        checkpoint_path = find_latest_checkpoint(checkpoint_dir)
    if final_step is None and checkpoint_path is not None:
        step_from_name = _extract_step_number(checkpoint_path)
        if step_from_name >= 0:
            final_step = step_from_name
    checkpoint_sha256 = (
        sha256_file(checkpoint_path) if checkpoint_path is not None and checkpoint_path.is_file() else None
    )

    lineage = _extract_lineage_dict(
        trainer,
        manifest_path=manifest_path,
        manifest_sha256=manifest_sha256,
        tokenizer_path=tokenizer_path,
        tokenizer_sha256=tokenizer_sha256,
        resumed_from=resumed_from,
        resumed_from_sha256=resumed_from_sha256,
        checkpoint_dir=checkpoint_dir,
        checkpoint_path=checkpoint_path,
        checkpoint_sha256=checkpoint_sha256,
        start_step=start_step,
        final_step=final_step,
        authorization=authorization,
    )

    report: dict[str, Any] = {
        "schema_version": 1,
        "model": "Adam",
        "trainer": "AdamJointTrainer",
        "status": "completed",
        "checkpoint_dir": str(checkpoint_dir),
        "checkpoint_path": str(checkpoint_path) if checkpoint_path is not None else None,
        "checkpoint_sha256": checkpoint_sha256,
        "resumed_from": str(resumed_from) if resumed_from is not None else None,
        "start_step": start_step,
        "final_step": final_step,
        "metrics": train_metrics,
        "validation": report_validation,
        "lineage": lineage,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    atomic_write_text(
        report_path,
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )
    return report


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for ``train_adam.py``."""
    parser = argparse.ArgumentParser(
        description=(
            "Official authorization-gated launcher for AdamJointTrainer. "
            f"Requires both --approve-training and {AUTH_ENV_VAR}={AUTH_ENV_VALUE}."
        )
    )
    parser.add_argument(
        "--approve-training",
        action="store_true",
        help="Explicit owner approval required to authorize training.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path("manifest.json"),
        help="Path to the validated Adam dataset manifest.json.",
    )
    parser.add_argument(
        "--tokenizer",
        type=Path,
        default=Path("tokenizer.json"),
        help="Path to the trained owner-owned tokenizer.json.",
    )
    parser.add_argument(
        "--checkpoint-dir",
        type=Path,
        default=DEFAULT_CHECKPOINT_DIR,
        help="Directory for saving and auto-resuming adam-step-*.pt checkpoints.",
    )
    parser.add_argument(
        "--resume",
        type=Path,
        default=None,
        help="Optional explicit checkpoint path to resume from.",
    )
    parser.add_argument(
        "--kaggle-input-dir",
        type=Path,
        default=DEFAULT_KAGGLE_INPUT_DIR,
        help=f"Fallback Kaggle input checkpoint directory (default: {DEFAULT_KAGGLE_INPUT_DIR}).",
    )
    parser.add_argument(
        "--report-path",
        type=Path,
        default=None,
        help=f"Output report path (default: <checkpoint-dir>/{REPORT_FILENAME}).",
    )
    parser.add_argument(
        "--steps",
        type=int,
        default=100,
        help="Number of training steps to run.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=1,
        help="Training micro-batch size.",
    )
    parser.add_argument(
        "--lr",
        type=float,
        default=3e-4,
        help="Optimizer learning rate.",
    )
    parser.add_argument("--max-seconds", type=float, default=0.0, help="Stop and save after this many seconds of training (0 = no limit).")
    parser.add_argument("--eval-batches", type=int, default=4, help="Held-out micro-batches per family read before and after training (0 = off).")
    parser.add_argument(
        "--save-every",
        type=int,
        default=100,
        help="Checkpoint save interval in steps.",
    )
    parser.add_argument(
        "--device",
        type=str,
        default=None,
        help="Optional compute device override (e.g. 'cuda' or 'cpu').",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    args = parse_args(argv)
    try:
        report = run_training(args)
    except PermissionError as exc:
        print(f"[ADAM][AUTH DENIED] {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
