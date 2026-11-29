# OneCore executive handover

Updated: 2026-11-29 (descendant-aware CPU process-tree RSS sampling fixed and CI verified; no training started)

## Canonical product state

**OneCore is one model, one active implementation, one tokenizer, one joint trainer and one checkpoint lineage.** The only active implementation is `onecore-ai/src/onecore/v3/` on `research/onecore-v3-implementation`.

The repository owner's current architecture decision is **`onecore-v3-corrected-spec-3`**:
- **32,000 text BPE tokens** in a **33,048-token unified vocabulary**.
- **86,152,897 trainable parameters**.
- Width 1,024; four unique Transformer blocks reused across three cycles (12 applications); eight heads; SwiGLU width 2,730; RMSNorm; context 512.
- One shared semantic Transformer, shared embedding and tied text output projection.
- Native T-LDM uses 16 latent slots and the same core/head, adding zero parameters; objective weight 0.15 for text/tool.
- Unified ID ranges: text 0–31,999; vision 32,000–32,511; audio 32,512–32,767; motion 32,768–33,023; special 33,024–33,047.

This supersedes corrected-spec-2 (4,096 text tokens, 5,144 unified IDs and 57,579,201 parameters). The change creates a new full configuration fingerprint and checkpoint lineage. Do not load old-config checkpoints as corrected-spec-3.

## Parameter, storage and FLOPs accounting

The unified embedding/tied output matrix grows by 27,904 rows × 1,024 dimensions = 28,573,696 parameters, from 57,579,201 to **86,152,897**.

Theoretical storage estimates (not measured memory): FP32 parameters 344,611,588 bytes; FP16 parameters 172,305,794 bytes; AdamW FP32 moments 689,223,176 bytes; parameter-plus-moments estimate 1,033,834,764 bytes; full training-state estimate 1,378,446,352 bytes.

Config-aware analytic FLOPs:
- Joint training update at T=128: 1,516,166,184,960.
- Joint training update at T=512: 6,136,611,471,360.
- Five-family forward dense sum for paths text/tool/image/audio/video = 1,514,126,278,656.
- Corresponding dense training sum = 4,542,378,835,968.
These are analytic counts only, not CPU benchmarks.

## Tokenizer provenance and adoption — verified

The active corrected-spec-3 tokenizer is the immutable original 32K byte-level BPE artifact:
- Source workflow run **45336933362** (head `065daaa646a9b8ba1a3908476202bb4acddecd5c`).
- Artifact **14894835517**, name `onecore-v3-tokenizer-45325008221`, size **394,036 bytes**, archive SHA-256 `47246c85500ed2647aacfd00187dacf4dedae1f10b180910ff55f71463851bd6`.
- Source file `onecore-v3-tokenizer-run605-vocab32000.json`; JSON SHA-256 `569f1b61e017dcf5c8ba9fef22a8002cc48d5ea3c26504bdae83f53834d00e76`.
- Source sidecar SHA-256 `b60e5077767f79b1316635ed45343ed5c59ce2602f41d24759a25a386ea33e16`.
- BPE / NFC / ByteLevel; exact vocabulary 32,000; 591,525 external TRAIN text records; manifest SHA-256 `d499968cdd5e1869ae7b5d9866261e8aad8fe091ad9096b13067bfb6a83f9205`; external row fingerprint `6d60d6a07fbd82932373c449735d1b73cd882bcd14390e07a60400c2cc97e720`; validation/test rows used 0; V2 tokenizer imported false.

Adoption run **46135570153** succeeded on code head `33f4ff0546b4a013c97b05f78d320e29a3b5fa1e`. It verified source run/artifact metadata, ZIP digest/size, exact member list, original JSON and sidecar hashes, vocabulary/special IDs and train-only evidence. It preserved the tokenizer JSON bytes exactly, with no refit and no validation/test data. It published artifact **15258954403**, name `onecore-v3-tokenizer-32000-adopted-45336933362`, size **787,772 bytes**, SHA-256 `0fb1339bded0560673dc794b02e25e72b8c2014d940d02a63940147908e809b0`. The new tokenizer-contract fingerprint is `57da186c1cd3a7a460ca2772e30908525f6538ce9104ebb1ca745ffbc9bedaed`.

The 4K artifact `15256164799` remains immutable historical evidence only; it is not active.

## Data lineage and caveats

- Pinned corpus artifact: `14892594659`, run `45325008221`; do not reacquire without proof of loss/expiry/corruption.
- Conversion report artifact: `14893020087`.
- External train coverage: text 591,525; tool 14,000; image 900; audio 1,100; video 100.
- Validation coverage: text 22,552; tool 400; image 10; audio 165; video 10.
- Test coverage: text 22,758; tool 400; image 10; audio 148; video 10.
- Provenance caveat: 37 historical source rows were not found and 1,302 non-external rows were excluded; no synthetic rows were added. Do not claim complete restoration of every historic source row.

## Implementation and verification status — current code head passed

The current implementation includes:
- corrected-spec-3 config, new configuration fingerprint, exact 86,152,897 parameter accounting and config-aware FLOPs;
- tokenizer-contract fingerprint independent of the full model tensor configuration, plus a byte-preserving adoption routine;
- canonical requests, CI assertions, tokenizer adoption workflow, training-workflow input verification, documentation, regression tests and source package;
- lazy public exports in onecore-ai/src/onecore/v3/__init__.py so tokenizer/config tooling does not load all training/data/evaluation dependencies unnecessarily;
- a corrected artifact-download redirect handler that does not forward GitHub bearer credentials to external signed storage URLs;
- descendant-aware Linux process-tree RSS sampling in resource_benchmark.py: the sampler walks every /proc/<pid>/task/<tid>/children list recursively and sums RSS for the parent, worker and visible descendants.

Current validated code head: **5eddc1e9ffbf5f9843197c1ea087a785ed828abb**.

Verification on the current corrected-spec-3 code head:
- CI push run **46233345742**: success; **210 tests passed in 12.52s**. Compile, exact architecture/parameter/FLOPs/T-LDM checks, the single-model/fail-closed policy and FineWeb-2 exact cursor-resume smoke test all passed.
- CI pull_request run **46233350938**: success; **210 tests passed in 9.25s**. The same complete Verify job passed.
- Regression test **test_monitored_subprocess_includes_grandchild_rss** exercises a worker that spawns a 32 MiB grandchild; the test passed as part of both 210-test suites.
- Source package run **46233345827**: success; source-only artifact **15299290625**, size **245,857 bytes**, SHA-256 `1547461c040756928ef02343a3aea22ba65d1cbed515d9a573586866939c91fb`.
- The writer-lease-only commit **627a766292e8aabe9d15dfe47985bc1d8a46585f** also produced successful Verify push/PR runs **46233266137** and **46233270355** (209 tests each); source-package run **46233266157** succeeded with artifact **15298188496**. Those runs predate the RSS code change and are not used as its test evidence.

In the two Verify runs for code head 5eddc1e, these optional jobs were **skipped**, not passed:
- Push run 46233345742: held-out evaluation job 141254328322; step-zero checkpoint audit 141254328545; corpus restore 141254328612; CPU resource measurement 141254328729.
- PR run 46233350938: held-out evaluation job 141254217250; corpus restore 141254217278; CPU resource measurement 141254217619; step-zero checkpoint audit 141254217640.
No Verify artifact was produced. The source-only package artifact is not a benchmark or checkpoint.

The corrected-spec-3 implementation is verified, but the model remains untrained. The RSS code fix improves the measurement harness; it does **not** constitute a real CPU benchmark or prove that the model fits the runner's memory envelope.

## Training and promotion gates

No optimizer update has been performed. There is no corrected-spec-3 CPU resource benchmark, no real-artifact step-zero checkpoint audit for this config/tokenizer fingerprint, no continuation audit and no trained held-out evaluation. Keep `.github/workflows/onecore-v3-training.yml` fail-closed with `&& false`.

Do not authorize an optimizer update until:
1. Real CPU benchmark measures process-tree peak RSS, loader throughput, per-family forward/backward timings and joint optimizer allocation for corrected-spec-3, corpus and tokenizer hashes.
2. Real-artifact step-zero checkpoint save/restore passes for the exact corrected-spec-3 config and adopted 32K tokenizer.
3. Five-family source/manifest gates pass and no conflicting run or writer is active.
4. Owner explicitly authorizes the first five joint optimizer updates, checkpointing every update.

After the first update, run a separate non-zero-step checkpoint continuation audit for AdamW moments, parent checkpoint SHA, global step, five-family cursors and RNG state before any longer segment. CI or analytic FLOPs never substitute for these gates.

## Pull request, branch and active lock

- Repository: jonsnow-org/Lena9.
- Active branch: research/onecore-v3-implementation.
- PR **#12**: https://github.com/jonsnow-org/Lena9/pull/12 — open, unmerged, target main; its head is the verified code commit 5eddc1e9ffbf5f9843197c1ea087a785ed828abb.
- main remains unchanged. Do not merge PR #12 while its target is main; this session's scope explicitly forbids changes to main. The RSS fix is already committed and verified on the active branch, with no uncommitted change left behind.
- PR #7 and issue #6 were reviewed and are unrelated to OneCore. No additional OneCore PR or issue was open.
- Session lease onecore-rss-tree-audit-20261129-0921 was acquired by commit 627a766292e8aabe9d15dfe47985bc1d8a46585f and is released in the final handover commit. At release, SESSION_LOCK.json is set to released and holder/session/expiry are cleared. The verified code head recorded at release is 5eddc1e9ffbf5f9843197c1ea087a785ed828abb.
- The lease is coordination only; it is not evidence that any model readiness gate passed.

## Latest maintenance session — 2026-11-29 (descendant-aware RSS measurement)

- Session window: 2026-11-29 06:21Z–06:27Z. Initial branch head: a2099579e6ef121a3969d52199d2bf105a2eb664. The four commits after the prior code head 33f4ff0 were documentation/lock-only changes; the source tree was otherwise unchanged before this session.
- Live reconciliation: canonical branch head and PR #12 were verified; no workflow was active at entry; SESSION_LOCK.json was released before lease acquisition. The latest 20 relevant OneCore runs reviewed were: 46136195022, 46136191623, 46136192043, 46136108369, 46136103988, 46136103996, 46136007608, 46136004250, 46136004203, 46135827011, 46135823169, 46135823139, 46135573821, 46135570132, 46135570153, 46135570126, 46135369568, 46135365352, 46135365272 and 46135343020. All completed relevant Verify/package/adoption runs succeeded except tokenizer adoption run 46135365352, which failed before publishing an artifact, and cancelled PR run 46135343020, which had no jobs.
- Failure reconciliation: run 46135365352 failed with HTTP 401 after urllib followed a GitHub signed-artifact redirect and attempted authentication against external storage. The redirect credential leak was fixed before this session in commit 33f4ff0546b4a013c97b05f78d320e29a3b5fa1e; tokenizer adoption later succeeded in run 46135570153. Do not retry the failed run or repeat adoption.
- Engineering change: commit 5eddc1e9ffbf5f9843197c1ea087a785ed828abb adds _load_process_tree_rss_bytes(root_pid), which recursively reads each process thread's children list under /proc and sums descendant VmRSS. _run_monitored_subprocess now samples from the benchmark parent PID, so grandchild worker processes are included instead of only the direct worker PID. The regression test test_monitored_subprocess_includes_grandchild_rss verifies this with a 32 MiB grandchild.
- Verification: push run 46233345742 and PR run 46233350938 both succeeded on 5eddc1e9ffbf5f9843197c1ea087a785ed828abb; 210 tests passed in each. Source-package run 46233345827 succeeded and published artifact 15299290625 (245,857 bytes; SHA-256 1547461c040756928ef02343a3aea22ba65d1cbed515d9a573586866939c91fb). The lease-only CI runs 46233266137/46233270355 also passed 209 tests each; they do not validate the RSS fix.
- Pinned artifact state checked live: corpus artifact 14892594659 and conversion-report artifact 14893020087 are present, unexpired and expire 2026-12-24; original tokenizer artifact 14894835517 is present, unexpired and expires 2027-02-22; adopted tokenizer artifact 15258954403 is present, unexpired and expires 2027-02-26. Their recorded SHA-256 digests match the immutable values above. Do not redownload the corpus, refit the tokenizer or repeat tokenizer adoption.
- Training gates remain closed: corrected-spec-3 has no successful real CPU RSS/throughput benchmark and no current-config real-artifact step-zero checkpoint audit. The optional benchmark, checkpoint audit, corpus restore and held-out evaluation jobs were skipped in both new Verify runs. No optimizer update or training occurred; the training workflow still contains its fail-closed && false guard. The older step-zero audit from a prior configuration is not valid for corrected-spec-3 and must not be reused.
- Provenance caveat remains: 37 historical source rows were not found and 1,302 non-external rows were excluded; no synthetic rows were added. Do not claim complete restoration of every historical source row.
- Do not repeat: runs 46135365352/46135343020; successful tokenizer adoption 46135570153; corpus conversion/restoration; old-config checkpoint audit; or any prior benchmark attempt with unchanged code/inputs. Do not start optimizer training, run a benchmark without the authorized manual workflow path, or weaken the training guard.
- Next exact engineering step: inspect onecore-ai/src/onecore/v3/resource_evidence.py functions verify_resource_benchmark_artifact and verify_resource_benchmark_report_binding against the report schema emitted by resource_benchmark._run_parent; extend only the existing tests in onecore-ai/tests/test_v3_resource_evidence.py if a concrete binding gap is found. Keep benchmark dispatch and optimizer training unexecuted until the required gates and owner authorization are satisfied.

## Mandatory multi-client coordination protocol

Every client must read `SESSION_PROTOCOL.md`, `AGENTS.md` and this complete handover before writing. Reconcile current branch HEAD, latest 20 relevant Actions runs, PRs and active tasks; acquire or renew the shared lock using compare-and-swap; write only to the single canonical branch. Record exact commits, test totals, workflow/job IDs, artifacts, failures and skipped gates. Never create another model/trainer/workflow/branch or bypass training gates.
