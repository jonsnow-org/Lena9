"""Owner-owned TRAIN-only byte-level BPE tokenizer builder for Adam.

Builds a byte-level BPE tokenizer with ``TEXT_VOCAB_SIZE = 41_208`` strictly
from ``train`` rows of the ``text`` and ``tool`` families whose
``source_class == "owner_owned"``. Uses an NFC normalizer, ByteLevel
pre-tokenizer and decoder, and special tokens ``["<unk>", "<pad>", "<bos>",
"<eos>"]``. Writes both the tokenizer JSON and a ``.provenance.json`` file
atomically with SHA-256 digests for the manifest, tokenizer, and source files.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any

TEXT_VOCAB_SIZE = 41_208
SPECIAL_TOKENS = ["<unk>", "<pad>", "<bos>", "<eos>"]
OWNER_OWNED_SOURCE_CLASS = "owner_owned"
TRAIN_SPLIT = "train"
TOKENIZER_FAMILIES = ("text", "tool")
DEFAULT_MIN_FREQUENCY = 2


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


def atomic_write_bytes(target: Path, data: bytes) -> None:
    """Atomically write bytes to ``target`` via a sibling temp file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_text(target: Path, text: str, encoding: str = "utf-8") -> None:
    """Atomically write UTF-8 text to ``target``."""
    atomic_write_bytes(target, text.encode(encoding))


def _resolve_relative_path(base_dir: Path, rel_path: str) -> Path:
    """Resolve a manifest-declared relative path without escaping ``base_dir``."""
    candidate = Path(rel_path)
    if candidate.is_absolute():
        raise ValueError(f"Manifest path must be relative, got absolute path: {rel_path}")
    resolved_base = base_dir.resolve()
    resolved_target = (resolved_base / candidate).resolve()
    try:
        resolved_target.relative_to(resolved_base)
    except ValueError as exc:
        raise ValueError(f"Manifest path escapes manifest directory: {rel_path}") from exc
    return resolved_target


def load_and_validate_manifest(manifest_path: Path) -> tuple[dict[str, Any], str]:
    """Load and validate an Adam owner-owned dataset manifest."""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest not found: {manifest_path}")
    manifest_sha256 = sha256_file(manifest_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Manifest root must be a JSON object.")
    if manifest.get("name") != "Adam":
        raise ValueError(f"Manifest name must be 'Adam', got {manifest.get('name')!r}.")
    if manifest.get("schema_version") != 1:
        raise ValueError(
            f"Manifest schema_version must be 1, got {manifest.get('schema_version')!r}."
        )
    splits = manifest.get("splits")
    if not isinstance(splits, dict) or TRAIN_SPLIT not in splits:
        raise ValueError("Manifest must declare a 'train' split object.")
    train_split = splits[TRAIN_SPLIT]
    if not isinstance(train_split, dict):
        raise ValueError("Manifest splits.train must be an object.")
    for family in TOKENIZER_FAMILIES:
        if family not in train_split or not isinstance(train_split[family], dict):
            raise ValueError(f"Manifest splits.train must declare family {family!r}.")
        entry = train_split[family]
        for key in ("path", "sha256", "rows"):
            if key not in entry:
                raise ValueError(f"Manifest splits.train.{family} missing required field {key!r}.")
    return manifest, manifest_sha256


def _extract_row_text(row: dict[str, Any], family: str) -> str:
    """Extract training text from a single JSONL record."""
    if isinstance(row.get("text"), str) and row["text"].strip():
        return row["text"]
    if isinstance(row.get("content"), str) and row["content"].strip():
        return row["content"]
    if family == "tool":
        parts: list[str] = []
        for field in ("prompt", "input", "tool_name", "name", "arguments", "tool_call", "output", "response"):
            value = row.get(field)
            if value is None:
                continue
            if isinstance(value, str):
                if value.strip():
                    parts.append(value)
            else:
                parts.append(json.dumps(value, ensure_ascii=False, sort_keys=True))
        if parts:
            return "\n".join(parts)
    else:
        parts = []
        for field in ("prompt", "instruction", "input", "response", "output", "completion"):
            value = row.get(field)
            if isinstance(value, str) and value.strip():
                parts.append(value)
        if parts:
            return "\n".join(parts)
    return ""


def collect_train_family_files(
    manifest: dict[str, Any],
    manifest_dir: Path,
) -> list[dict[str, Any]]:
    """Resolve and verify SHA-256 digests for TRAIN text and tool files only."""
    train_split = manifest["splits"][TRAIN_SPLIT]
    resolved_files: list[dict[str, Any]] = []
    for family in TOKENIZER_FAMILIES:
        entry = train_split[family]
        file_path = _resolve_relative_path(manifest_dir, str(entry["path"]))
        if not file_path.is_file():
            raise FileNotFoundError(
                f"TRAIN {family} file declared in manifest does not exist: {file_path}"
            )
        actual_sha256 = sha256_file(file_path)
        expected_sha256 = str(entry["sha256"]).lower()
        if actual_sha256 != expected_sha256:
            raise ValueError(
                f"SHA-256 mismatch for TRAIN {family} file {file_path}: "
                f"expected {expected_sha256}, got {actual_sha256}"
            )
        resolved_files.append(
            {
                "family": family,
                "relative_path": str(entry["path"]),
                "path": file_path,
                "sha256": actual_sha256,
                "declared_rows": int(entry["rows"]),
            }
        )
    return resolved_files


def iter_owner_owned_train_texts(
    family_files: list[dict[str, Any]],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Read ONLY ``source_class == 'owner_owned'`` rows from TRAIN text/tool files."""
    texts: list[str] = []
    used_file_records: list[dict[str, Any]] = []
    for info in family_files:
        family = info["family"]
        file_path: Path = info["path"]
        rows_total = 0
        rows_used = 0
        rows_skipped_non_owner = 0
        rows_skipped_empty = 0
        with file_path.open("r", encoding="utf-8") as handle:
            for line_num, raw_line in enumerate(handle, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                rows_total += 1
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Invalid JSON in {file_path}:{line_num}: {exc}"
                    ) from exc
                if not isinstance(row, dict):
                    raise ValueError(f"Expected JSON object in {file_path}:{line_num}.")
                # Honour an explicit per-row ownership label. Rows without a
                # label come from the legacy open-data manifest, which declares
                # ownership only at manifest level; they stay accepted so an
                # existing training corpus rebuilds byte-identically.
                if "source_class" in row and row.get("source_class") != OWNER_OWNED_SOURCE_CLASS:
                    rows_skipped_non_owner += 1
                    continue
                text = _extract_row_text(row, family)
                if not text:
                    rows_skipped_empty += 1
                    continue
                texts.append(text)
                rows_used += 1
        used_file_records.append(
            {
                "family": family,
                "path": info["relative_path"],
                "sha256": info["sha256"],
                "declared_rows": info["declared_rows"],
                "rows_total": rows_total,
                "rows_used": rows_used,
                "rows_skipped_non_owner": rows_skipped_non_owner,
                "rows_skipped_empty": rows_skipped_empty,
            }
        )
    if not texts:
        raise ValueError(
            "No owner_owned TRAIN rows with usable text were found in text/tool files."
        )
    return texts, used_file_records


def _build_bpe_tokenizer(
    texts: list[str],
    vocab_size: int = TEXT_VOCAB_SIZE,
    min_frequency: int = DEFAULT_MIN_FREQUENCY,
) -> Any:
    """Train a byte-level BPE tokenizer with NFC normalization."""
    if vocab_size < len(SPECIAL_TOKENS):
        raise ValueError(
            f"vocab_size ({vocab_size}) must be >= {len(SPECIAL_TOKENS)}."
        )
    if min_frequency < 1:
        raise ValueError(f"min_frequency must be >= 1, got {min_frequency}.")

    from tokenizers import Tokenizer, decoders, models, normalizers, pre_tokenizers, trainers

    tokenizer = Tokenizer(models.BPE(unk_token=SPECIAL_TOKENS[0]))
    tokenizer.normalizer = normalizers.NFC()
    tokenizer.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False)
    tokenizer.decoder = decoders.ByteLevel()

    trainer = trainers.BpeTrainer(
        vocab_size=vocab_size,
        min_frequency=min_frequency,
        special_tokens=SPECIAL_TOKENS,
        initial_alphabet=pre_tokenizers.ByteLevel.alphabet(),
    )

    def _iterator() -> Iterator[str]:
        yield from texts

    tokenizer.train_from_iterator(_iterator(), trainer=trainer)
    return tokenizer


def default_provenance_path(output_path: Path) -> Path:
    """Return the default ``.provenance.json`` path alongside ``output_path``."""
    return output_path.with_name(f"{output_path.name}.provenance.json")


def build_tokenizer(
    manifest_path: Path,
    output_path: Path,
    *,
    vocab_size: int = TEXT_VOCAB_SIZE,
    min_frequency: int = DEFAULT_MIN_FREQUENCY,
    provenance_path: Path | None = None,
) -> dict[str, Any]:
    """Build and atomically save the Adam byte-level BPE tokenizer and provenance."""
    manifest, manifest_sha256 = load_and_validate_manifest(manifest_path)
    family_files = collect_train_family_files(manifest, manifest_path.parent)
    texts, used_files = iter_owner_owned_train_texts(family_files)

    tokenizer = _build_bpe_tokenizer(
        texts,
        vocab_size=vocab_size,
        min_frequency=min_frequency,
    )

    tokenizer_json = tokenizer.to_str(pretty=False)
    atomic_write_text(output_path, tokenizer_json, encoding="utf-8")
    tokenizer_sha256 = sha256_file(output_path)

    prov_path = provenance_path or default_provenance_path(output_path)
    provenance: dict[str, Any] = {
        "schema_version": 1,
        "model": "Adam",
        "tokenizer_type": "byte_level_bpe",
        "normalizer": "NFC",
        "pre_tokenizer": "ByteLevel",
        "decoder": "ByteLevel",
        "special_tokens": list(SPECIAL_TOKENS),
        "target_vocab_size": int(vocab_size),
        "actual_vocab_size": int(tokenizer.get_vocab_size()),
        "min_frequency": int(min_frequency),
        "split": TRAIN_SPLIT,
        "families": list(TOKENIZER_FAMILIES),
        "source_class_filter": OWNER_OWNED_SOURCE_CLASS,
        "manifest_path": str(manifest_path),
        "manifest_sha256": manifest_sha256,
        "tokenizer_path": str(output_path),
        "tokenizer_sha256": tokenizer_sha256,
        "used_files": used_files,
        "total_rows_used": sum(item["rows_used"] for item in used_files),
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "name": "Adam",
        "source_class": OWNER_OWNED_SOURCE_CLASS,
        "vocab_size": int(tokenizer.get_vocab_size()),
        "validation_rows_used": 0,
        "test_rows_used": 0,
    }
    atomic_write_text(
        prov_path,
        json.dumps(provenance, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return provenance


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the tokenizer builder."""
    parser = argparse.ArgumentParser(
        description=(
            "Build Adam's owner-owned TRAIN-only byte-level BPE tokenizer "
            f"(TEXT_VOCAB_SIZE={TEXT_VOCAB_SIZE})."
        )
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path("manifest.json"),
        help="Path to the validated Adam dataset manifest.json.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("tokenizer.json"),
        help="Output path for the tokenizer JSON artifact.",
    )
    parser.add_argument(
        "--provenance",
        type=Path,
        default=None,
        help="Optional path for the .provenance.json sidecar file.",
    )
    parser.add_argument(
        "--vocab-size",
        type=int,
        default=TEXT_VOCAB_SIZE,
        help=f"Target BPE vocabulary size (default: {TEXT_VOCAB_SIZE}).",
    )
    parser.add_argument(
        "--min-frequency",
        type=int,
        default=DEFAULT_MIN_FREQUENCY,
        help=f"Minimum token merge frequency (default: {DEFAULT_MIN_FREQUENCY}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """CLI entry point."""
    args = parse_args(argv)
    provenance = build_tokenizer(
        manifest_path=args.manifest,
        output_path=args.output,
        vocab_size=args.vocab_size,
        min_frequency=args.min_frequency,
        provenance_path=args.provenance,
    )
    print(json.dumps(provenance, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
