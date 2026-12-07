# OneCore low-bit research roadmap

The single OneCore model currently uses full-precision parameters. Low-bit storage and quantization-aware training remain future experiments; no quantized checkpoint or alternate runtime is currently part of the model.

Before quantization work:

1. Complete a reproducible full-precision CPU/resource baseline for the current model configuration.
2. Train and independently evaluate one real-data checkpoint across text, tool, image, audio and video.
3. Establish per-family quality and latency baselines.
4. Compare ternary/1.58-bit quantization-aware training and per-layer/per-channel calibration using approved training activations.
5. Pack ternary symbols with a documented binary format and round-trip tests.
6. Measure actual target-device CPU latency, peak memory and output quality.

Use `onecore.v3.report.build_report()` for the canonical parameter and storage report. Storage estimates are theoretical, not proof of a quantized runtime, measured RAM or quality improvement. No quality gate may be inferred from training loss alone.
## Current v3 CPU, tool, and donor utilities

Three supporting modules are now implemented under `onecore.v3`:

- `quantization.py` (`onecore.v3.quantization`): provides `configure_cpu_runtime`, `quantize_v3_for_cpu` (dynamic INT8 quantization on `nn.Linear` copies), and `benchmark_cpu_quantization`.
- `tool_runtime.py` (`onecore.v3.tool_runtime`): provides `parse_tool_call`, allowlisted deterministic tools (`math_eval`, `json_extract`, `text_stats`), `execute_tool_call` (which rejects disallowed tools), and `evaluate_two_step_workflow`.
- `donor_discovery.py` (`onecore.v3.donor_discovery`): provides `CURATED_CPU_SWIGLU_DONORS`, `rank_donor_candidates`, and `discover_hf_swiglu_donors` with safe offline fallback to curated donors.

### Honest status note

- **Base training weights remain in full precision**: all base model parameters are kept in full precision (FP32) and are never overwritten by quantization helpers.
- **INT8 quantization is for CPU inference only**: `quantize_v3_for_cpu` produces a separate dynamically quantized copy strictly for CPU inference benchmarking/deployment, not for training.
- **Model is still pre-training**: no trained checkpoint exists yet, and all quantization/tool/donor utilities currently support pre-training preparation and CPU evaluation only.
