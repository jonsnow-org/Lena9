# OneCore Improvements — Analysis & Practical Roadmap (2026-12-22)

Deep review of `onecore-v3-corrected-spec-3` based on current source (core.py, training.py, config.py, evaluation.py, runner.py).

## Current Architecture Summary
- 86,152,897 trainable parameters (exact, tied embedding/LM head).
- Width 1024, 4 unique recurrent blocks × 3 cycles, 8 heads, SwiGLU, RMSNorm.
- Context 512, absolute positional embeddings.
- Native T-LDM: adaptive_avg_pool compression (parameter-free) + shared blocks for thinking/writing + linear interpolate.
- Unified vocabulary 33,048 (32k text BPE + 512 vision + 256 audio + 256 motion + 24 special).
- Joint training: one micro-batch per family (text/tool/image/audio/video) then single optimizer step.
- Strict provenance, fail-closed training, held-out evaluation ready.

## Strengths
- True single-model multimodal design.
- Zero-extra-param T-LDM.
- Excellent lineage / checkpoint / evaluation contracts.
- Donor MLP grafting research path already exists.

## Weaknesses (Zero-budget Constraints)
1. Context 512 is too short for practical use.
2. T-LDM compressor (adaptive average pool) loses local detail; linear interpolate is weak.
3. Full multi-head attention (no GQA) limits future context scaling.
4. Losses are basic (CE + MSE + commitment). No strong perceptual / contrastive terms in the main objective.
5. Codebook usage can collapse without continuous monitoring.
6. Documentation lags actual training status on external Google/Colab/Kaggle runs.

## Concrete Non-Breaking Improvements Applied / Recommended

### 1. Codebook Usage Monitoring
The model already has `codebook_usage()` and `initialize_codebook()`. Call them periodically during training or evaluation and log `usage_fraction`. If it drops below ~0.3, re-seed from recent encoder features.

### 2. T-LDM Compression
Current `compress_to_latents` is intentionally parameter-free. For better local retention without new parameters, a weighted pool (higher weight on recent tokens) can be added as a drop-in replacement later.

### 3. Curriculum
Start with shorter sequences and lower T-LDM weight (0.05), then ramp to the configured 0.15. Prefer text/tool early.

### 4. Evaluation
Use the existing `evaluate_v3_heldout_splits` after every authorized segment.

### 5. Future Architecture Version
RoPE + GQA + longer context + learned compressor would require a new contract and cannot reuse current checkpoints.

## Training Status Note
Repository documentation states no optimizer updates have occurred. External Google/Colab/Kaggle runs should have their latest report and checkpoint hash committed so the repo remains the source of truth.

Generated after full source review.
