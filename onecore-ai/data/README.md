# OneCore data and source registry

The source registry supplies acquisition and provenance configuration for the single OneCore model. It does not define another model, tokenizer, or training path.

## Active model and tokenizer contract

The active model contract is **`onecore-v3-corrected-spec-3`**:

- Text BPE vocabulary: **32,000**.
- Unified vocabulary: **33,048**.
- Trainable parameters: **86,152,897**.
- Shared semantic Transformer: width 1,024, four unique blocks reused over three recurrent cycles (12 applications), eight attention heads, SwiGLU hidden width 2,730, context 512.
- Native T-LDM: 16 latent slots, reuses the shared core and tied text head, adds zero trainable parameters; objective weight 0.15 for text/tool.

The previous corrected-spec-2 figures (4,096 text tokens, 5,144 unified IDs and 57,579,201 parameters) are historical and are not the active data/model contract.

The active 32K tokenizer is the byte-identical byte-level BPE preserved through adoption:

- Original source: workflow run `45336933362`, artifact `14894835517`, archive SHA-256 `47246c85500ed2647aacfd00187dacf4dedae1f10b180910ff55f71463851bd6`, source JSON SHA-256 `569f1b61e017dcf5c8ba9fef22a8002cc48d5ea3c26504bdae83f53834d00e76`, source evidence SHA-256 `b60e5077767f79b1316635ed45343ed5c59ce2602f41d24759a25a386ea33e16`.
- Adopted corrected-spec-3 artifact: run `46135570153`, artifact `15258954403`, name `onecore-v3-tokenizer-32000-adopted-45336933362`, size 787,772 bytes, archive SHA-256 `0fb1339bded0560673dc794b02e25e72b8c2014d940d02a63940147908e809b0`.
- Tokenizer JSON bytes remain unchanged; vocabulary is 32,000; 591,525 external TRAIN text rows were used as the original fit evidence; validation/test rows used: 0; refit performed: false.

The immutable training request intentionally identifies the original tokenizer source artifact and source evidence. The training workflow validates that source pair, downloads it, then calls `adopt_v3_tokenizer` and `verify_v3_tokenizer` with the current `V3Config` before passing the re-attested tokenizer output to the runner. The source artifact and adopted artifact are therefore distinct provenance/output stages, not competing active tokenizers. The training workflow remains fail-closed; this documentation does not claim that an optimizer run has occurred.

## Five training families

OneCore data is grouped into text, tool-use, image, waveform-audio and video families. These families share one semantic Transformer, one parameter set and one checkpoint lineage. Modality codecs and flow heads remain inside the same model.

The pinned conversion report records the following external-only coverage:

| Split | Text | Tool | Image | Audio | Video |
|---|---:|---:|---:|---:|---:|
| Train | 591,525 | 14,000 | 900 | 1,100 | 100 |
| Validation | 22,552 | 400 | 10 | 165 | 10 |
| Test | 22,758 | 400 | 10 | 148 | 10 |

The report records 654,088 converted records from 655,427 input rows, zero synthetic records added, 1,302 rows excluded as non-external, and 37 historical source rows not found. Do not describe this as complete restoration of every historical row.

## Manifest contract and split isolation

The canonical manifests are `train.jsonl`, `validation.jsonl` and `test.jsonl`. Each accepted record preserves its ID, task, split, source ID, immutable source revision, source-row SHA-256 and any media asset references. Media assets resolve beneath `data/assets/`.

Supported task labels include `text`, `tool_use`, `image_caption`, `image_reconstruction`, `audio_text`, `audio_reconstruction`, `video_caption` and `video_reconstruction`.

- `train.jsonl` is the only manifest consumed by optimizer updates.
- `validation.jsonl` is reserved for diagnostics.
- `test.jsonl` remains independent held-out evaluation data.
- The 32K tokenizer fit used external TRAIN text rows only; validation/test rows were not used.
- Manifest gates validate record identity, external provenance classification, split isolation, payload availability and asset hashes.

The `external` data class is a provenance classification, **not a license or commercial-use approval**.

## Pinned corpus and source-registry snapshot

The existing five-family corpus is stored in GitHub Actions artifact `14892594659` from run `45325008221`; its conversion report is artifact `14893020087`. The corpus snapshot contains manifests, source metadata and media payloads only. It is not model weights, optimizer state or a checkpoint. Do not reacquire this pinned corpus unless evidence shows the exact artifact is missing, expired or corrupt.

`corpus-source-snapshot-45325008221.yaml` is the immutable registry snapshot used when creating the pinned corpus. It is used only by the explicit corpus-restore operation. `sources.yaml` is the current active acquisition registry.

There is one verified setting difference for `stack_v2_code`:

- In the immutable corpus snapshot: `enabled: true`, `requires_access: true`, `required_for_training: false`.
- In the current active `sources.yaml`: the same source has `enabled: false`, while the access and required-for-training flags remain the same.

The pinned conversion report exposes aggregate task/family counts, not source-ID-level row counts. It therefore does not establish whether any `stack_v2_code` rows entered the corpus. Preserve the immutable snapshot and do not infer source inclusion, access approval or licensing from the registry flag.

## Source access, licensing and commercial use

The current registry has 58 source definitions: 48 enabled, 10 disabled and 10 marked `requires_access: true`. Access authorization and license permission are separate requirements.

The source registry and manifest schema do not carry license, commercial-use or human-review evidence fields, and no source-license evidence/review file is tracked under `onecore-ai/`. Consequently, commercial rights for the corpus are **unverified**. Do not treat an external URL, source revision, row hash, enabled flag or `external` data class as permission to train or distribute commercially. Before commercial use, each source must undergo a documented human terms/rights review, including any access restrictions.

## Streaming cursor

`src/onecore/crawlers.py` provides the resumable streaming cursor used by the canonical data pipeline. Cursor identity includes the pipeline, source, configuration, split and immutable source revision; compatible historic cursor snapshots remain readable.
