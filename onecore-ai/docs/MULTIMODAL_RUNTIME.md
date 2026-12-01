# OneCore V3 — multimodal runtime contract

This document describes the single corrected-spec-3 model under src/onecore/v3/. All listed tasks use the same checkpoint, 32K text tokenizer, 33,048-token unified vocabulary and 86,152,897-parameter shared model. No additional model or external weights are loaded.

## Supported task paths

| Task | Runtime operation | Input | Output |
|---|---|---|---|
| Text | generate_text | Text prompt | Text |
| Image generation | generate_image | Optional text prompt and target dimensions | RGB image tensor / image file |
| Image perception | describe_image | RGB image | Text caption/description |
| Audio generation | generate_audio | Optional text prompt and duration in samples | 24 kHz waveform / WAV |
| Speech transcription | transcribe_audio | Mono/stereo waveform at a declared sample rate | Text transcript |
| Video generation | generate_video_chunks | Optional text prompt, frame count, dimensions and chunk size | Ordered RGB frame chunks |
| Video export | _save_video_chunks via CLI | Generated frame chunks and FPS | H.264 MP4 (video-only, no audio track) |

Paired training records can supervise both directions: media→caption/transcript and text→media. The deterministic direction is varied by external row and epoch when the source row actually contains a supported paired caption/transcript. Missing captions are not fabricated. Image/audio/video batches keep their existing reconstruction and vector-quantization losses; native T-LDM remains limited to text/tool batches as required by corrected-spec-3.

## CLI examples

All commands require a trusted checkpoint and its exact SHA-256. Replace the sample paths and digest with values produced by the checkpoint audit; no trained checkpoint is currently certified.

```bash
# Text-conditioned image generation (dimensions must be multiples of patch_size=8).
onecore --checkpoint model.pt --checkpoint-sha256 <sha256> --task image \
  --prompt 'a small house beside a tree' --height 128 --width 128 --output image.png

# Image-to-text visual description (captioning, not general VQA/detection).
onecore --checkpoint model.pt --checkpoint-sha256 <sha256> --task vision \
  --input photo.jpg --max-new-tokens 96

# Text-conditioned waveform generation, written as 24 kHz WAV.
onecore --checkpoint model.pt --checkpoint-sha256 <sha256> --task audio \
  --prompt 'gentle instrumental melody' --duration-seconds 3 --output audio.wav

# Speech transcription. Input sample rate is detected from the audio file and resampled to 24 kHz.
onecore --checkpoint model.pt --checkpoint-sha256 <sha256> --task transcribe \
  --input speech.wav --max-new-tokens 128

# Generate 120 frames at 24 FPS and stream them to a playable MP4.
onecore --checkpoint model.pt --checkpoint-sha256 <sha256> --task video \
  --prompt 'a red ball rolling across a table' --frames 120 --fps 24 \
  --height 64 --width 64 --output clip.mp4
```

## Safe tool execution — explicit opt-in only

The inference runtime can generate one tool-call JSON payload and, only when explicitly enabled, pass it to a fixed local allowlist. Tool output is untrusted until it passes strict parsing and per-tool argument validation. The runtime is disabled by default.

\`\`\`bash
# Requires a trusted, non-zero-step checkpoint. This runs only the built-in local allowlist.
onecore --checkpoint model.pt --checkpoint-sha256 <sha256> --task tool \\
  --enable-safe-tools --prompt 'Convert 2.5 km to meters'
\`\`\`

Only these deterministic tools are available:

- \`calculator\`: bounded arithmetic over numeric literals, parentheses and \`+\`, \`-\`, \`*\`, \`/\`, \`//\`, \`%\` and bounded integer powers.
- \`unit_convert\`: length (\`m\`, \`km\`, \`cm\`, \`mm\`, \`mi\`, \`ft\`, \`in\`), mass (\`kg\`, \`g\`, \`mg\`, \`lb\`) and time (\`s\`, \`min\`, \`h\`, \`day\`) conversions.

The payload must be one JSON object with exactly \`name\` and \`arguments\`; duplicate keys, extra keys, unknown tools, non-finite numbers, oversized payloads and invalid arguments are rejected. Only one tool call is executed per request. There is no shell, arbitrary Python/code execution, filesystem access, network access, dynamic plugin loading or tool chaining. \`--enable-safe-tools\` is accepted only with \`--task tool\`; without it, execution remains disabled and fails closed.

This is a tested execution boundary, not evidence that the untrained model can reliably choose tools. No tool-use quality or model quality is certified before a trained checkpoint passes independent held-out evaluation.

## Resource and sequence limits

- The model context is 512 tokens. Image generation emits one visual code per patch; height and width must be positive multiples of eight. The number of patches plus prompt/special tokens must fit the shared context. With no prompt, the image-code budget is at most 510 patches (roughly 176×176 for a square image); text prompts reduce that budget. Default generation size is 64×64.
- Image perception preserves source aspect ratio and fits the image into a patch budget that reserves space for generated text. It returns a text description; it is not an object detector, segmenter or unrestricted visual question-answering system.
- Video training intentionally samples a contiguous deterministic window of at most four frames from the original video row. Different epochs may sample other windows. Each sampled frame is resized to 64×64 for the current training objective; source files and source manifests remain unchanged.
- Video inference is not limited to four frames: it accepts 1–1,200 frames and yields frame chunks. The shared 512-token context and per-frame patch budget still apply. CLI export encodes the chunks to H.264 MP4 at the requested FPS without accumulating the whole clip in memory. The MP4 currently contains no audio track.
- Audio inference accepts one mono or stereo recording per call. Input is polyphase-resampled to 24 kHz and transcribed in successive 10-second chunks. Generated audio is synthesized from the model's 80-bin log-mel representation using 24 Griffin–Lim iterations; this is a baseline waveform reconstruction, not a neural vocoder.
- The model's current configured image size remains 64, patch size 8, audio sample rate 24 kHz, and maximum training video window four frames. This work does not alter the corrected-spec-3 configuration fingerprint or add trainable parameters.

## Verification status and caveats

The multimodal unit/regression suite exercises conditioned image generation, image captioning, audio generation and transcription, WAV write/read, more-than-four-frame video generation, batched video shape, extreme image aspect ratios, paired training directions, and real MP4 encode/readback of fixed decoded frames. The full repository Verify workflow also checks exact parameters, the single-model boundary, the fail-closed trainer and FineWeb-2 cursor resume.

Passing tests establish code-path behavior only. They do not establish visual quality, intelligible speech, musical quality, temporal coherence or task accuracy. No OneCore V3 optimizer update or independent held-out quality evaluation has occurred. Training remains blocked on the real-corpus CPU resource benchmark, the exact current-config real-artifact step-zero checkpoint save/restore audit, five-family provenance checks and explicit owner authorization for the first five joint updates.
