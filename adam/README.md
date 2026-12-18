# ADAM — Standalone Clean-Room Model (Isolated from OneCore V3)

This directory is **strictly isolated** from `onecore-ai/` and `OneCore-V3-Training`.
- **No imports** from `onecore-ai/`
- **Dedicated Kaggle notebook:** `mahasyaan/adam-model-training` (separate CPU slot)
- **Dedicated workflow:** `.github/workflows/adam-kaggle-train.yml`
- **Dependencies:** `numpy` only (clean-room random init, zero third-party weights)

## Analysis of `adam_final_complete.py`
- Passes `19/20` acceptance tests locally (`Test 15` only fails when `/mnt/data/brain.db.json` is absent).
- Core trainable components right now:
  - `AdamJepaPyramid` (`chunk == window == 32768`, `8x4096` sub-chunks, AdamW MSE loss).
  - `AdamTLDM` (20-step denoising diffusion conditioned on `goal`, `mem`, and 6-dim `heart`).
- Honest limitation to address in Stage 2:
  - Current `train_jepa` and `train_core` use **synthetic vectors** (`np.random.randn`), and `AdamLanguage.decode_to_text` returns template strings.
  - Real `data/` (Arabic/English/Turkish text, code, 360 panoramas, real `brain.db.json`) must be plugged in before claiming production language or reasoning quality.
