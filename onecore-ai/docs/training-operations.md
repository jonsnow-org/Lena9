# OneCore — canonical training operations

## Single operating path

OneCore has one model implementation, one tokenizer, one joint trainer and one checkpoint lineage. Use only these workflows:

- `.github/workflows/onecore-ci.yml`: canonical integrity tests and explicitly selected real-artifact gates.
- `.github/workflows/onecore-v3-tokenizer.yml`: immutable 32K tokenizer adoption and evidence verification; it does not refit.
- `.github/workflows/onecore-v3-training.yml`: the only optimizer-training workflow; it remains fail-closed.

Do not use notebook-based training, a second request file, an alternate trainer or any legacy model directory.

## Active architecture contract

The active model is `onecore-v3-corrected-spec-3`:
- Text vocabulary: **32,000 BPE tokens**.
- Unified vocabulary: **33,048 IDs** (text, vision 512, audio 256, motion 256, special 24).
- Exact trainable parameter count: **86,152,897**.
- Width 1,024; four unique Transformer blocks; three recurrent cycles; eight attention heads; hidden size 2,730; context 512.
- One shared Transformer, tied text embedding/output head and native T-LDM with 16 latent slots; T-LDM adds zero parameters and its text/tool loss weight is 0.15.

Corrected-spec-3 supersedes corrected-spec-2 (4,096 text tokens, 5,144 unified IDs, 57,579,201 parameters). It creates a new configuration fingerprint and checkpoint lineage; old-config checkpoints are not compatible.

## Immutable corpus and tokenizer inputs

The external five-family corpus remains pinned as artifact `14892594659` from run `45325008221`, SHA-256 `302e6eb082ad82ee892b00153ac068f60505cdf5de5d14f3b82a919e576740a2`. Conversion report artifact `14893020087` has SHA-256 `151677083079aee3cfe5a39cbe07fbd47908e9c74560312cef9c137c64fcd1ba`. Do not redownload or reacquire these immutable inputs without proof of loss, expiry or corruption.

The active tokenizer was adopted unchanged from:
- Source run `45336933362`, artifact `14894835517`, name `onecore-v3-tokenizer-45325008221`.
- Source ZIP size 394,036 bytes; SHA-256 `47246c85500ed2647aacfd00187dacf4dedae1f10b180910ff55f71463851bd6`.
- Original tokenizer JSON SHA-256 `569f1b61e017dcf5c8ba9fef22a8002cc48d5ea3c26504bdae83f53834d00e76`.
- Original evidence sidecar SHA-256 `b60e5077767f79b1316635ed45343ed5c59ce2602f41d24759a25a386ea33e16`.
- BPE, NFC and ByteLevel; exact 32,000 vocabulary; 591,525 external TRAIN text records; manifest SHA-256 `d499968cdd5e1869ae7b5d9866261e8aad8fe091ad9096b13067bfb6a83f9205`; external-row fingerprint `6d60d6a07fbd82932373c449735d1b73cd882bcd14390e07a60400c2cc97e720`; validation/test rows used 0; V2 tokenizer imported false.

Adoption verification is complete. Run **46135570153** succeeded and published re-attested artifact **15258954403**, name `onecore-v3-tokenizer-32000-adopted-45336933362`, size **787,772 bytes**, SHA-256 `0fb1339bded0560673dc794b02e25e72b8c2014d940d02a63940147908e809b0`. The run verified the source run/artifact metadata, ZIP digest, JSON and sidecar hashes, BPE/NFC/ByteLevel contract, exact vocabulary, special IDs and train-only provenance. The JSON bytes were preserved exactly; `tokenizer_bytes_modified=false`, `refit_performed=false`. New tokenizer-contract fingerprint: `57da186c1cd3a7a460ca2772e30908525f6538ce9104ebb1ca745ffbc9bedaed`.

The previous 4K tokenizer artifact `15256164799` remains immutable historical evidence and is not active.

## First authorized training segment

The sole immutable request is `onecore-ai/v3-training-request.json`:

| Setting | Value |
|---|---:|
| Updates per authorized segment | 5 |
| Total schedule | 20,000 |
| Warmup | 200 |
| Learning rate | 0.0003 |
| Weight decay | 0.1 |
| Gradient clipping | 1.0 |
| Checkpoint cadence | Every update |
| AdamW betas | (0.9, 0.95) |
| CPU threads | 4 |
| Seed | 20261124 |
| Native T-LDM weight | 0.15 |

One joint optimizer update accumulates one micro-batch per family in this order: text, tool, image, audio, video; it performs one optimizer step after the five objectives are accumulated.

## Required gates before any optimizer update

1. Architecture/configuration: corrected-spec-3, exact parameter count, config fingerprint, FLOPs and regression tests.
2. External corpus: immutable source manifests and media hashes; independent train/validation/test splits; external-only rows and five-family coverage. Preserve the 37-missing-historical-row and 1,302-excluded-non-external-row caveat.
3. Tokenizer: independent byte/hash/vocabulary verification and binding to the external train manifest; no V2 tokenizer or validation/test fitting.
4. CPU resources: real process-tree peak RSS, throughput, per-family forward/backward timings and joint objective/AdamW allocation from the production V3 loader.
5. Media shape distributions: image width/height, audio duration/sample rate/channels, and video frame count/duration/dimensions/FPS.
6. Checkpoint: real-artifact save/restore with the exact trainer optimizer and LambdaLR schedule, global step, data cursors, Python/NumPy/Torch RNG, hashes and parent lineage.
7. Multi-session trainer: serialized canonical workflow, bounded segments, atomic checkpoint writes, exact step counts, resumable source cursors and artifact integrity.
8. Inference/API/CLI: hash-pinned CPU path, multimodal media handling and a tested fixed local calculator/unit-conversion allowlist; execution is disabled by default and requires explicit CLI opt-in.
9. Independent evaluation: validation/test-only metrics bound to a trained non-zero-step checkpoint; no training-loader or optimizer mutation; no invented quality thresholds.

All nine technical gates must be reviewed before training. Gates 1–8 pass for the current canonical code and safe inference boundary; gate 9 is implemented but cannot be executed without a completed non-zero-step checkpoint. This does not certify model or tool-use quality. A separate data-rights gate remains blocked until each source has documented human-reviewed terms and permission evidence. The owner must explicitly authorize the first five optimizer updates. The training workflow remains fail-closed.

## Separate data-rights gate

Manifest validity, source names, URLs, artifact identity and SHA-256 integrity do not establish permission to train or distribute commercially. Before any commercial training use, a human reviewer must record per source: exact source/revision, applicable license or terms, permitted training and redistribution uses, any access restrictions, reviewer, review date, decision and immutable evidence reference/hash. Unknown or access-restricted sources remain unapproved. The current registry has no license/rights/permission fields and no saved human review evidence; do not infer approval.

The historical/current `stack_v2_code` enabled-state mismatch must be reconciled against per-source manifest row counts before any training use. The conversion report currently provides aggregate family/split counts only.

## After the first update

Before any longer run, perform a separate non-zero-step continuation audit. It must prove populated AdamW moments, exact parent-checkpoint SHA, advanced five-family/source cursors, scheduler/global step and Python/NumPy/Torch RNG states survive save/restore.

## Current verified state

- Current V3 code head: `c535b25ff418fac517c428974af685ebc949a6df`; PR #12 remains open and unmerged. Its existing diff still includes eight paths outside `onecore-ai/`; no such path was changed in this session.
- Verify runs #982/#983 passed 264 tests on the current code head; compile, architecture/FLOPs, single-model/training guard and FineWeb-2 cursor-resume checks passed. Optional real-artifact CPU, corpus restore, checkpoint and held-out jobs were skipped.
- Real CPU benchmark #948 / artifact 15412697164 passed on a tagged push (not workflow_dispatch): 4 CPU threads, no CUDA, 20 joint steps / 100 micro-batches, 4.09712 joint steps/s, process-tree peak RSS 4,568,768,512 bytes, conservative bound 5,175,058,432 bytes, zero optimizer updates. The latest manual run #943 failed before the subsequent fixes; no successful manual-dispatch run exists.
- The benchmark report includes full external-train media distributions: 900 images, 1,100 audio rows and 100 videos. Audio durations/source sample rates and video frame counts/durations/dimensions/FPS are recorded in the report.
- Corrected real-artifact step-zero audit #970 / artifact 15437381306 passed with `LambdaLR`, warmup 200, total steps 20,000, learning rate 0.0003 and weight decay 0.1. It restored model/optimizer/scheduler and RNG, validated 20,607 asset hashes and 22 zeroed source cursors, downloaded zero media bytes and performed zero optimizer updates.
- Step-zero audit #954 / artifact 15420906387 used `StepLR`; it is historical and superseded, not valid evidence for the actual trainer schedule.
- The training loader and held-out evaluation loader both use the configured four-frame limit. The donor-weight audit module/job/test have been removed; its historical run #964 artifact remains unapproved and must not be reused.
- The only training workflow remains fail-closed with `&& false`. No optimizer update, trained checkpoint, non-zero continuation audit or independent held-out quality evaluation exists.
- Inference is hash-pinned and CPU-capable. The fixed local calculator/unit-conversion tool runtime is implemented and CI-tested; execution remains disabled by default and requires explicit opt-in. This does not certify model tool-use quality.
- Keep the 37 missing historical source rows / 1,302 excluded non-external rows caveat. Do not claim complete restoration of every historical row or quality certification.

