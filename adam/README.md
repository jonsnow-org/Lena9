# Adam

Adam is the single canonical model identity. Legacy labels and prototype size presets are not model variants.

## Canonical design

- Width: 1,024.
- Ten language Transformer layers and ten 360-degree vision Transformer layers.
- Grouped-query attention: 16 query heads and 4 KV heads.
- SwiGLU feed-forward width: 3,232.
- RMSNorm and RoPE.
- Unified vocabulary: 42,256 IDs (41,208 text, 512 vision, 256 audio, 256 motion, 24 control).
- Working context: 32,768 tokens; sliding local attention window: 4,096.
- Vision: 256×512 panoramas represented as 16×16 patches.
- Audio front end: 24 kHz, 80-bin log-mel representation.
- Video: up to four contiguous frames with motion-code prediction.
- JEPA 360 student/EMA teacher, collapse guard and SIGReg-style latent regularization.
- TLDM masked-latent reasoning and future-trajectory diffusion head.
- Seven memory types: sensory, working, episodic, semantic, procedural, prospective and emotional.
- Seven orchestration roles and five thinking modes.

The registered implementation has **307,585,856 trainable parameters**. This is an exact module count, checked against the model's registered trainable tensors. It differs from the older draft's hand-written 307,537,920 estimate by 47,936 parameters (about 0.016%). The actual registered count is authoritative.

## Integration package status

The locally assembled source bundle contains the unified implementation:
- `adam.py`: model, shared multimodal backbone, memory, cognition, tool routing and checkpoint primitives.
- `training.py`: owner-data manifest validation, five-family loader, gated joint trainer, optimizer/checkpoint lineage and resume state.
- `tokenizer.py`: owner-owned TRAIN-only byte-level BPE preparation.
- `preflight.py`: read-only readiness audit.
- `runtime.py`: optional isolated computer/browser runtime adapter.
- `test_adam.py`: tests that do not train the model.

The complete validated bundle is distributed separately from this Git branch. The GitHub branch currently contains the architecture and data-contract documentation; its older prototype entry files have not yet been replaced by the new source modules. Therefore this branch is not yet a completed source-code merge and must not be treated as the final repository implementation. The stale partial archive fragments and the workflow that referred to missing files were removed instead of being left as broken artifacts.

## Training is locked

**Training has not started and is not authorized.** No workflow is permitted to launch training. The trainer requires both:
1. Explicit owner approval when constructing the trainer.
2. `ADAM_TRAINING_AUTHORIZED=yes` in the environment.

Authorization is re-checked at the lowest public optimizer-update boundary, so calling the update method directly cannot bypass a revoked authorization. The local verification command only compiles code and runs unit tests; it has no training command, Kaggle push or model-launch action. The former scheduled Kaggle training workflow was removed from both the default branch and this staging branch.

No real training corpus or trained checkpoint is included. The model is randomly initialized and is not quality-certified. Owner-owned and provenance-verified data, a tokenizer fitted only on TRAIN text/tool rows, preflight, resource measurement and independent held-out evaluation remain required before a later training decision.

## Data contract

Use `adam/manifest.schema.json` as the manifest schema. A valid manifest must identify `Adam`, use schema version 1 and mark data ownership as `owner_owned`. It must declare exactly five families (`text`, `tool`, `image`, `audio`, `video`) under each of `train`, `validation` and `test`, with relative paths, SHA-256 digests and row counts. JSONL records carry stable IDs and owner-ownership labels; media records also pin their asset digest.

The tokenizer is fitted only on owner-owned TRAIN text/tool records. Validation and test data are not used to fit it. Do not commit raw datasets, personal-memory databases, tokenizer outputs, model weights or checkpoints; the Adam `.gitignore` excludes these local artifacts.

## Browser and computer runtime

The optional Vercel desktop adapter can create a remote Linux desktop with browser, terminal and live screen-relay stream. It requires Sandbox CLI 4.12.0+, an authenticated Vercel project/team and a suitable Sandbox entitlement. It is not provisioned by importing the Python module or running tests.

Desktop creation begins with network egress denied. When configured, an explicit domain allowlist is applied as the sandbox's restricted network policy; failure to apply the policy stops the sandbox. Browser navigation, shell commands, desktop input and file transfers are approval-gated. Local transfers stay inside the configured workspace and remote paths stay inside `/vercel/sandbox`. Viewer URLs are bearer secrets and must never be logged, committed or posted publicly. Resuming a persistent sandbox restores files but not running processes; a fresh stream is started with a new viewer token. The stream is video-only; desktop audio is not included.

## Verification

From the `adam/` directory:

```bash
python -m py_compile adam.py training.py tokenizer.py runtime.py preflight.py test_adam.py
python -m pytest -q
```

The test suite does not call `backward()`, `optimizer.step()` or the training loop. A passing test suite validates software contracts only; it is not proof of learned language capability or model quality.
