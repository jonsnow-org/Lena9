# OneCore executive handover

Updated: 2026-11-30 (live readiness audit; benchmark fix CI-verified but manual CPU measurement still pending; source-registry drift and tokenizer-request mapping risk recorded)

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

The active corrected-spec-3 tokenizer is the byte-identical 32K byte-level BPE distributed through the adopted artifact; the original artifact remains provenance input only:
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

## Data rights and license review status — unresolved

- The active `data/sources.yaml` registry contains 58 source definitions: 48 enabled, 10 disabled and 10 marked `requires_access: true`.
- The source registry and `data/manifest.schema.json` contain no license, commercial-use or human-review evidence fields. No license-review or license-evidence file is tracked under `onecore-ai/`.
- No repository-backed human license review is recorded for these sources. Commercial eligibility therefore remains unverified; source names, URLs, access flags and SHA-256 digests are not permission evidence. Do not mark any source commercially approved until a human review and its actual terms/evidence are recorded.
- Access authorization and license permission are separate checks. The 10 access-restricted sources remain subject to their access controls.

## Implementation and verification status — current code head passed

The current implementation includes:
- corrected-spec-3 config, new configuration fingerprint, exact 86,152,897 parameter accounting and config-aware FLOPs;
- tokenizer-contract fingerprint independent of the full model tensor configuration, plus a byte-preserving adoption routine;
- canonical requests, CI assertions, tokenizer adoption workflow, training-workflow input verification, documentation, regression tests and source package;
- lazy public exports in onecore-ai/src/onecore/v3/__init__.py so tokenizer/config tooling does not load all training/data/evaluation dependencies unnecessarily;
- a corrected artifact-download redirect handler that does not forward GitHub bearer credentials to external signed storage URLs;
- descendant-aware Linux process-tree RSS sampling in resource_benchmark.py: the sampler walks every /proc/<pid>/task/<tid>/children list recursively and sums RSS for the parent, worker and visible descendants.
- fail-closed source classification in onecore/data.py: known local bootstrap, synthetic-curriculum and owner-created URIs override conflicting explicit external labels; unknown local URIs cannot be promoted by external/staged/reviewed labels.

Current validated code head: **b02ef865866f773358cfe8a168b5d2715d5de75e**.

Verification on the current corrected-spec-3 code head:
- Push Verify run **#874**, ID **46366680311**, job **141674340220**: **success**, **225 tests passed in 28.31s**. Compile, exact parameter/config/FLOPs/T-LDM checks, single-model/fail-closed policy and FineWeb-2 exact cursor-resume all passed.
- PR Verify run **#875**, ID **46366686417**, job **141674413342**: **success**, **225 tests passed in 9.19s**; the complete Verify job passed.
- New regression coverage proves the exact historical tokenizer source/run pair resolves to the adopted artifact, mismatched pairs fail closed, and CLI defaults pin the adopted artifact.
- Source package run **#72**, ID **46366680387**: success; source-only artifact **15352368250**, **252,284 bytes**, SHA-256 `5ddc204d2e4f454fa61fa0b59a5d0b98e95dbed10f19705594fc3b4fb58f322a`. It contains source only, not model weights, corpus or a checkpoint.
- In both Verify runs #874 and #875, CPU resource measurement, current-config step-zero checkpoint audit, corpus restore and held-out evaluation were **skipped**, not passed. These runs provide no RSS, throughput, checkpoint or quality evidence.
- The final tree comparison from entry head `d3dc7369e9b2b044d18dc7b597bc1ae0a207fe0f` to this implementation head changes only `onecore-ai/SESSION_LOCK.json`, `onecore-ai/src/onecore/v3/resource_benchmark.py` and `onecore-ai/tests/test_v3_resource_benchmark.py`. `.github/workflows/onecore-ci.yml` is restored byte-for-byte to its entry blob; no out-of-scope workflow change remains.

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
- PR **#12**: https://github.com/jonsnow-org/Lena9/pull/12 — open, unmerged, target main; it contains the verified implementation commit `b02ef865866f773358cfe8a168b5d2715d5de75e` and this handover update.
- `main` remains unchanged at `10c4f01663bd65e30335bfe7b4ed3cdfe6584815`. Do not merge PR #12 while its target is main; the owner explicitly forbids changes to main. The adopted-tokenizer benchmark fix is committed and verified on the active branch.
- PR #7 and issue #6 were reviewed and are unrelated to OneCore. No additional OneCore PR or issue was open.
- Session lease `onecore-benchmark-adopted-tokenizer-20261130-01` was acquired with compare-and-swap commit `9e366d1b2aec135e7b5b50e707af203516117fc3` and is released atomically with this handover commit. At release, `SESSION_LOCK.json` is set to released and holder/session/expiry are cleared. Verified implementation head: `b02ef865866f773358cfe8a168b5d2715d5de75e`.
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
- Follow-up review in the next session inspected verify_resource_benchmark_artifact and verify_resource_benchmark_report_binding against _github_run_identity and the emitted report schema. The run/repository/ref/commit binding and GitHub artifact ID/name/size/digest/expiry/ownership checks align; no concrete gap was found, so no resource_evidence code change was made.

## Latest maintenance session — 2026-11-29 (fail-closed local-source classification)

- Initial branch head: `ba841b7f3787087707ad35cac03bf18ab0eeeb0f`. Lease acquisition commit: `a038f832de4bab5296deb64b85bd8ac20a859d57`. Code/test commit: `65335754a31b43dc2964c55bb7efac705650984f`. Only `onecore-ai/src/onecore/data.py` and `onecore-ai/tests/test_v3_manifest.py` changed in the code commit.
- Engineering change: `classify_record_data` now checks local URI provenance before explicit `data_class`. Known bootstrap, verified-curriculum and owner-created URIs cannot be relabeled external. Any other `local://` URI is non-external even when the explicit label is `external`, `external_staged` or `external_reviewed`. The regression test covers 12 combinations and deliberately supplies well-formed revision/hash metadata to prove that metadata shape cannot override local provenance.
- Verification: push Verify run **46234013650** and PR Verify run **46234017763** both succeeded on code head `65335754a31b43dc2964c55bb7efac705650984f`; **222 tests passed** in 9.10s and 10.44s respectively. The compile, architecture/FLOPs/T-LDM, single-model/fail-closed policy and FineWeb-2 cursor-resume steps also passed. Source package run **46234013675** succeeded; artifact **15298608762**, size **248,193 bytes**, SHA-256 `6abe981b97a4df73b2fd682a757631683ea875a9eb2a47c142baae12ed15a175`.
- In push run 46234013650, corpus restore job 141256174115, held-out evaluation job 141256174387, step-zero checkpoint audit job 141256174719 and CPU benchmark job 141256174832 were **skipped**. In PR run 46234017763, checkpoint audit job 141256220168, held-out evaluation job 141256220169, corpus restore job 141256220645 and CPU benchmark job 141256220706 were **skipped**. These are not passes.
- The previous session's descendant-aware RSS fix remains verified: commit `5eddc1e9ffbf5f9843197c1ea087a785ed828abb`, with 210 tests passing in push/PR runs 46233345742 and 46233350938. The RSS sampler fix does not substitute for a real CPU benchmark.
- Resource-evidence review: `_github_run_identity` emits run ID, repository, ref and SHA; report binding checks those exact fields. Artifact metadata verification checks the successful manual run identity, successful required jobs, artifact name, positive size/ID, SHA-256 format, expiry state and owning run. Existing regression tests cover mismatches; no concrete binding gap was found.
- CPU benchmark status: the only manual dispatches found on this branch remain runs **681**, **700** and **736**, all failed. Run 681's failure artifact reports only 16 eligible video rows against 100 required (84 rejected by resource caps); run 736 failed tests before the benchmark gate; no new manual CPU run has occurred after the RSS fix. Failure artifact 15033704533 is 593 bytes with SHA-256 `5852f1f58228f458fef3ca2ad1729e7d4633677dab8c8995622971a9e3df4abd`; it is not a measurement.
- Checkpoint status: no corrected-spec-3 step-zero audit, completed training checkpoint, non-zero-step continuation proof or held-out evaluation exists. The older audit artifact 15114513841 (SHA-256 `74b2ad26addbd974ed7eafd57dc8b68baeed19a8426c83051c5becde2d25dca9`) is only a 1,494-byte report for `onecore-v3-prototype-2`: global_step 0, optimizer_updates 0, optimizer_state_entries 0, checkpoint_file_retained false and quality_certified false. Its recorded checkpoint hash is not a retained checkpoint file and is not compatible evidence for corrected-spec-3.
- Artifact integrity checked live: corpus artifact 14892594659 SHA-256 `302e6eb082ad82ee892b00153ac068f60505cdf5de5d14f3b82a919e576740a2` and conversion report 14893020087 SHA-256 `151677083079aee3cfe5a39cbe07fbd47908e9c74560312cef9c137c64fcd1ba` remain present/unexpired through 2026-12-24. Adopted tokenizer artifact 15258954403 SHA-256 `0fb1339bded0560673dc794b02e25e72b8c2014d940d02a63940147908e809b0` remains present/unexpired through 2027-02-26. The source package artifact is code-only and contains no weights or corpus.
- Data rights: registry/schema review found 58 sources (48 enabled, 10 disabled, 10 access-restricted), no license/commercial-review fields and no tracked license evidence files. No source was reclassified or approved; commercial rights remain unverified pending documented human review. Conversion lineage still records 37 unmatched historical rows and 1,302 non-external rows excluded, with zero synthetic rows added; this does not prove license eligibility.
- No CPU benchmark, corpus restore, checkpoint audit, held-out evaluation or optimizer training was run or requested in this session. The `&& false` training guard remains untouched. The next external prerequisite is an owner-initiated manual CPU benchmark for corrected-spec-3; after it passes, run the real-artifact step-zero audit and obtain explicit owner authorization before any optimizer update.

## Latest maintenance session — 2026-11-30 (corrected-spec-3 resource-report contract)

- Initial code head: `6573ff4abfc3d08cfc3ae53a83cfd3dc07a1f17f`. Session lease acquired with commit `c693d705566c0edc3bee1353f436929760f3d3dd`; code/test commit: **`e2ddb10ecb99924f9209f79ec5bb536a3f740351`**.
- Root cause: `src/onecore/v3/runner.py::_validate_resource_evidence` still required the earlier prototype's `39,906,568` trainable parameters. That contradicted corrected-spec-3's exact model report and would reject a genuinely measured report from the current model.
- Fix: the fail-closed validator now requires architecture `onecore-v3-corrected-spec-3`, the exact live config fingerprint, **86,152,897** trainable parameters, text vocabulary **32,000**, and unified vocabulary **33,048**. It continues to bind the report to the exact manifest bundle, train manifest, tokenizer SHA, zero optimizer updates, CPU-only/thread settings, five-family measurements, production-loader sample quotas and measured process-tree RSS.
- Regression coverage: `tests/test_v3_runner.py` fixture now reflects the actual corrected-spec-3 model report. A new test rejects the old 39,906,568 parameter count, corrected-spec-2 architecture/4,096 text vocabulary and 5,144 unified vocabulary. This prevents the stale gate from silently returning.
- Verification on the exact code commit:
  - Push Verify run **#863**, ID `46311351012`: **success**, **223 passed in 39.06s**; compile, exact parameter/FLOPs/T-LDM checks, single-model/fail-closed checks and FineWeb-2 cursor-resume all passed.
  - PR Verify run **#864**, ID `46311355963`: **success**, **223 passed in 30.74s**; the complete Verify job passed.
  - Source package run **#67**, ID `46311351015`: **success**; artifact `15329238784`, name `onecore-source-code-e2ddb10ecb99924f9209f79ec5bb536a3f740351`, **250,422 bytes**, SHA-256 `3e8569253f4d07d08291647859709692201d6b0fd425ac05daa7f9886d959161`. It is a source-only archive, not model weights or a checkpoint.
- In both Verify runs #863 and #864, the real CPU benchmark, step-zero checkpoint audit, corpus restore and held-out evaluation jobs were **skipped**, not passed. No benchmark was measured, no checkpoint audit was performed, no optimizer update occurred and the training workflow's `&& false` guard remains unchanged.
- Current branch head at code verification: `e2ddb10ecb99924f9209f79ec5bb536a3f740351`. PR **#12** remains open and unmerged; no human review submission or PR comment is recorded. `main` remains unchanged at `10c4f01663bd65e30335bfe7b4ed3cdfe6584815`. Do not merge before required review.
- Continuation point: the next actual readiness task is an owner-initiated `workflow_dispatch` CPU resource benchmark for corrected-spec-3 and the adopted 32K tokenizer; only after it passes should the current-config real-artifact step-zero checkpoint audit run. The available GitHub connection exposes no workflow-dispatch operation, so this session did not simulate or bypass that manual gate. Explicit owner authorization remains mandatory before the first five-update training segment.
- Do not repeat successful tokenizer adoption, corpus acquisition, or source-package generation on unchanged inputs.

## Latest maintenance session — 2026-11-30 (CPU benchmark adopted-tokenizer binding)

- Session window: 2026-11-30 06:20Z–06:33Z (09:20–09:33 Europe/Istanbul). Initial live branch head: `d3dc7369e9b2b044d18dc7b597bc1ae0a207fe0f`. The full handover, `SESSION_PROTOCOL.md`, `AGENTS.md`, active README/architecture, V3 requests, resource-benchmark source/tests and existing CI workflow were reviewed before editing.
- Coordination: no other valid writer lease or active OneCore Actions run existed at entry. The shared lease was acquired by CAS commit `9e366d1b2aec135e7b5b50e707af203516117fc3`. The latest 20 OneCore runs were reconciled; all were terminal at close. The automation inventory showed one enabled daily OneCore task; the separate one-time hourly task is disabled. No duplicate task, branch, PR or workflow was created.
- Root cause from manual CPU benchmark Run **#867**, ID `46312824484`, on the entry head: Verify job `141502883624` succeeded, but benchmark job `141503315633` failed before any measurements. `resource_benchmark.py::_run_parent` opened source tokenizer artifact `14894835517` and passed its historical sidecar directly to `verify_v3_tokenizer`, which raised `ValueError: V3 tokenizer architecture version mismatch`. The failed report explicitly records `optimizer_updates=0` and `checkpoint_writes=0`; it contains no RSS or throughput measurements. Failure artifact `15330604382` is only **1,083 bytes**, SHA-256 `302a4e70b296f359afb7eb6023da3e3596d334dbaf63f7a8209c7f5960518306`; it is failure evidence, not a benchmark result. Corpus restore, checkpoint audit and held-out evaluation jobs were skipped.
- Adopted artifact rechecked: tokenizer adoption Run `46135570153` completed successfully, preserving the original tokenizer JSON bytes and performing no refit. It published adopted artifact `15258954403`, name `onecore-v3-tokenizer-32000-adopted-45336933362`, size **787,772 bytes**, archive SHA-256 `0fb1339bded0560673dc794b02e25e72b8c2014d940d02a63940147908e809b0`; tokenizer JSON SHA-256 remains `569f1b61e017dcf5c8ba9fef22a8002cc48d5ea3c26504bdae83f53834d00e76`, vocabulary **32,000**, and `refit_performed=false`. This immutable artifact is the one the benchmark must verify and download.
- Engineering change: `onecore-ai/src/onecore/v3/resource_benchmark.py` now pins the adopted artifact and adds `_resolve_tokenizer_artifact_selection`. The existing manual-only workflow still passes its historical source artifact/run pair; the code accepts only that exact pair as an explicit alias, resolves it to adopted artifact `15258954403` / run `46135570153`, verifies the adopted artifact's exact metadata, downloads that artifact, and records requested/resolved IDs in progress and final report. Any other mismatched pair fails closed. CLI defaults also point directly to the adopted artifact. No tokenizer fitting, adoption rerun, corpus restore or checkpoint operation was performed.
- Scope correction and intermediate failures: an initial commit `672b0a52aaddd114f7c2cb50e9f123b1986499db` briefly changed `.github/workflows/onecore-ci.yml`, which was outside the owner's `onecore-ai/` scope. Commit `50b62332179ebd7059e49fbac6f61c0fcc4ad66c` restored that workflow file to its original entry blob and moved the compatibility resolution entirely into `onecore-ai/`. Its new regression test initially used boolean comparison results instead of numeric IDs; push/PR Verify runs #872/#873 each reported **1 failed, 224 passed**. Commit `b02ef865866f773358cfe8a168b5d2715d5de75e` corrected the assertion. The final branch diff from the entry head contains no file outside `onecore-ai/`.
- Final verification: push Verify #874 (`46366680311`) and PR Verify #875 (`46366686417`) both passed with **225 tests**. Source package #72 (`46366680387`) succeeded with artifact `15352368250` (252,284 bytes; SHA-256 `5ddc204d2e4f454fa61fa0b59a5d0b98e95dbed10f19705594fc3b4fb58f322a`). The lease-only Verify runs #868/#869 and intermediate code runs #870/#871 also completed; they are not substitutes for final #874/#875. The 20-run inventory at close contained 17 successes and three failures: #867 (real benchmark failed before measurement), #872 and #873 (intermediate test assertion, fixed in #b02ef865).
- Current governance: PR #12 remains open/unmerged, target `main`; `main` remains `10c4f01663bd65e30335bfe7b4ed3cdfe6584815`. Issue #6 is unrelated; no other OneCore PR/issue was open. No model training, optimizer update, checkpoint write/audit, corpus restore, held-out evaluation or manual CPU benchmark occurred. The training workflow's `&& false` guard remains untouched.
- Exact continuation point: the only remaining prerequisite before the current-config checkpoint audit is a **new** owner-triggered run of the existing manual-only `.github/workflows/onecore-ci.yml` on the current branch, with `benchmark_v3_resources=true` and `restore_v3_corpus=false`. The connected GitHub actions do not expose workflow dispatch, so this run was not launched here; do not repeat #867 unchanged. After a successful real CPU report, continue at `onecore-ai/src/onecore/v3/checkpoint_audit.py::audit_real_artifacts` through the existing step-zero audit job. Keep optimizer training closed until that audit passes and the owner explicitly authorizes the first five updates.

## Latest maintenance session — 2026-11-30 (post-adoption readiness and provenance audit)

- Initial live branch HEAD: `b6d75c8fa0b5388bd99a00c43cbd25f931e072a5`. This audit acquired the shared writer lease by compare-and-swap commit **`2a760317af71127b9cb6c24a14066d1ca6199f46`** against that exact HEAD. This session changed no source code, request, workflow, corpus, tokenizer, checkpoint or training files; only this handover and `SESSION_LOCK.json` are updated.
- Latest code verification before the audit:
  - Push Verify **#876**, run `46367280318`, job `141675791920`: success, **225 passed in 14.64s**.
  - PR Verify **#877**, run `46367287383`, job `141675814658`: success, **225 passed in 9.52s**.
  - The lease-only documentation/lock verification also completed: push Verify **#878**, run `46370652540`, job `141686436675`, **225 passed in 24.81s**; PR Verify **#879**, run `46370659171`, job `141686457963`, **225 passed in 25.77s**.
  - In all four Verify runs, CPU benchmark, corpus restore, current-config step-zero checkpoint audit and held-out evaluation were **skipped**, not passed. For #878, skipped jobs were `141687025312` (CPU), `141687025910` (corpus), `141687025321` (checkpoint), `141687024537` (held-out); for #879 they were `141687100258`, `141687100196`, `141687100230`, `141687100456` respectively.
  - Source package run **#73**, `46367280327`, published code-only artifact `15353235485`, **253,984 bytes**, SHA-256 `eadc86760552c6d6672fca99d94022597129fdef1e984766aefbe4a5f4b46904`. It contains no model weights, corpus or checkpoint.
- Manual CPU benchmark remains unproven. The only `workflow_dispatch` in the latest 100 branch runs is run **#867**, `46312824484`, created 2026-11-29 21:33Z. Its Verify job succeeded, but benchmark job `141503315633` failed before measurement in `verify_v3_tokenizer` with `ValueError: V3 tokenizer architecture version mismatch`. Failure artifact `15330604382` is 1,083 bytes, SHA-256 `302a4e70b296f359afb7eb6023da3e3596d334dbaf63f7a8209c7f5960518306`; it records `optimizer_updates=0` and `checkpoint_writes=0`, with no RSS or throughput measurements.
- The failure's code cause is already fixed and CI-verified on code commit **`b02ef865866f773358cfe8a168b5d2715d5de75e`**: `resource_benchmark.py` accepts only the exact historical source pair (artifact `14894835517`, run `45336933362`) as a compatibility alias, then downloads/verifies the adopted corrected-spec-3 tokenizer artifact `15258954403` from run `46135570153`. Regression tests reject other mismatched pairs. **No manual benchmark has been dispatched after this fix**, so the fix is not a successful CPU measurement. Do not treat #867 as a pass or repeat it unchanged.
- Live artifact metadata:
  - Corpus `14892594659`: 24,432,975,285 bytes, GitHub SHA-256 `302e6eb082ad82ee892b00153ac068f60505cdf5de5d14f3b82a919e576740a2`, present and unexpired through 2026-12-24 05:23:01Z.
  - Conversion report `14893020087`: 892,194 bytes, GitHub SHA-256 `151677083079aee3cfe5a39cbe07fbd47908e9c74560312cef9c137c64fcd1ba`, present and unexpired through 2026-12-24 05:22:58Z.
  - Adopted tokenizer `15258954403`: 787,772 bytes, GitHub SHA-256 `0fb1339bded0560673dc794b02e25e72b8c2014d940d02a63940147908e809b0`, present and unexpired through 2027-02-26 10:31:20Z. The tokenizer JSON SHA-256 remains `569f1b61e017dcf5c8ba9fef22a8002cc48d5ea3c26504bdae83f53834d00e76`; vocabulary is 32,000. GitHub artifact metadata reports the archive digests; no archive was downloaded or rehashed in this session.
- Synthetic-data isolation review: `classify_record_data` gives local fixture provenance precedence over conflicting external labels; the V3 loader admits only `external_record_is_trainable` rows and requires immutable external provenance. The conversion report records zero synthetic rows added, 1,302 non-external rows excluded and 37 historical rows not found. This is positive code/report evidence, not a byte-for-byte re-audit of every corpus record.
- Source-rights review remains unresolved: current `data/sources.yaml` has 58 definitions (48 enabled, 10 disabled, 10 with `requires_access: true`); the registry/schema contain no license or commercial-approval fields, and no license evidence/review files are tracked under `onecore-ai/`. No source was approved or reclassified.
- New source-registry drift: the immutable corpus snapshot `data/corpus-source-snapshot-45325008221.yaml` has `stack_v2_code.enabled=true`, `requires_access=true`, `required_for_training=false`; current `data/sources.yaml` has the same source disabled. No source-level conversion evidence reviewed here proves whether StackV2 rows entered the corpus. Reconcile source IDs/counts against the conversion report before any training; do not infer access or commercial rights from this snapshot.
- New pre-training integration risk: `v3-training-request.json` still names the historical tokenizer source pair (run `45336933362`, artifact `14894835517`, ZIP SHA-256 `47246c85500ed2647aacfd00187dacf4dedae1f10b180910ff55f71463851bd6`, 394,036 bytes), while the adopted artifact is run `46135570153`, artifact `15258954403`, SHA-256 `0fb1339bded0560673dc794b02e25e72b8c2014d940d02a63940147908e809b0`, 787,772 bytes. The compatibility resolver added in the predecessor applies to the CPU benchmark only. The training-workflow consumer was not inspected or changed because it is outside the user-authorized `onecore-ai/` scope. Before any training, verify that the training path supplies the adopted JSON and corrected-spec-3 evidence sidecar; do not assume the old source sidecar is compatible. The request was intentionally left unchanged pending that contract check.
- Checkpoint/training state: no completed optimizer-training run or retained corrected-spec-3 training checkpoint was found in the latest 100 branch runs. The older checkpoint audit is prototype-2, step zero, has zero optimizer updates and says the checkpoint file was not retained. No non-zero-step resume proof or held-out evaluation exists. The latest Verify runs skipped the current-config checkpoint and held-out jobs. Model quality remains uncertified and training remains blocked.
- PR/governance: PR **#12** remains open and unmerged, with no submitted reviews or PR comments; `main` remains `10c4f01663bd65e30335bfe7b4ed3cdfe6584815`. The latest commit before this audit changed only `onecore-ai/`, but the overall PR diff against `main` still contains historical changes/removals under `.github/actions/` and `.github/workflows/`. This session did not modify those paths. Because the current user scope is strictly `onecore-ai/`, do not merge PR #12 until that pre-existing out-of-scope diff is separately reviewed and resolved.
- Decision: no additional code patch was justified in this session; the concrete benchmark code failure is already fixed and has 225-test CI coverage. The next external readiness action remains an owner-initiated manual CPU benchmark for the current branch/config. Only after a successful measurement should the current-config real-artifact step-zero checkpoint audit proceed. No benchmark was run or requested here, no checkpoint was created, no optimizer update occurred, and no training gate was weakened.

## Mandatory multi-client coordination protocol

Every client must read `SESSION_PROTOCOL.md`, `AGENTS.md` and this complete handover before writing. Reconcile current branch HEAD, latest 20 relevant Actions runs, PRs and active tasks; acquire or renew the shared lock using compare-and-swap; write only to the single canonical branch. Record exact commits, test totals, workflow/job IDs, artifacts, failures and skipped gates. Never create another model/trainer/workflow/branch or bypass training gates.
