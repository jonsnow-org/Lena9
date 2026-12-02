"""Fail-closed binding for the retained V3 donor-derived step-zero initialization artifact."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from .config import V3Config

API_ROOT = "https://api.github.com/repos"
EXPECTED_REPOSITORY = "jonsnow-org/Lena9"
EXPECTED_WORKFLOW_ID = 419034892
EXPECTED_WORKFLOW_PATH = ".github/workflows/onecore-ci.yml"
EXPECTED_BRANCH = "research/onecore-v3-implementation"
EXPECTED_RUN_ID = 46861131511
EXPECTED_HEAD_SHA = "8fbedce8516e037a5c543502ea6ac570488a4463"
EXPECTED_PUSH_TAG = "[run-v3-candidate-checkpoint-audit:46760558735]"
EXPECTED_VERIFY_JOB = "Verify the only OneCore model, architecture and tests"
EXPECTED_VERIFY_JOB_ID = 143390406453
EXPECTED_INITIALIZATION_JOB = "Save and restore donor-derived step-zero candidate from a completed donor run"
EXPECTED_INITIALIZATION_JOB_ID = 143391145896
EXPECTED_ARTIFACT_ID = 15591929962
EXPECTED_ARTIFACT_NAME = "onecore-v3-donor-initialization-checkpoint-46760558735"
EXPECTED_ARTIFACT_SIZE = 355646303
EXPECTED_ARTIFACT_DIGEST = "sha256:6d500adeaba5aa5e0f161a307995b5915f1d85c809f249a19fc6ddc902cb25ba"
EXPECTED_CHECKPOINT_SHA256 = "f4dc83135dbf48bface83fffe5c0859be99d0f3ae205341f27b4790d96bd9665"
EXPECTED_CHECKPOINT_BYTES = 347595795
EXPECTED_REPORT_SHA256 = "e40edb033bef01e69af72b22e9ec83fb45acd188a2597953132c86180fd544b6"
EXPECTED_CANDIDATE_SHA256 = "10b12af932d54168000deb7e45e49989068db86aefc5f6c49778084ce10f9da7"
EXPECTED_CONFIG_SHA256 = "ec8483dfc4e68c52e6e73cfe86ae80d5882cf26c3bde2f13583dfd0cdbd99451"
EXPECTED_MANIFEST_SHA256 = "aa4e835b895c6f6b135fd1798ac8cc10026bd21078cd53ef7327715bb4753af0"
EXPECTED_CONVERSION_REPORT_SHA256 = "5976ad7f5e3149a31bd1da67308bf228cf0afb31ba970e00481dda04b1f73941"
EXPECTED_TOKENIZER_SHA256 = "569f1b61e017dcf5c8ba9fef22a8002cc48d5ea3c26504bdae83f53834d00e76"
EXPECTED_TRAINING_REQUEST_SHA256 = "9426fbb26a631288ed46f23c3a2c0b42e986519b64b9f3005c80307219a9a7f9"
EXPECTED_DONOR = {
    "repo_id": "Qwen/Qwen3-0.6B-Base",
    "revision": "da87bfb608c14b7cf20ba1ce41287e8de496c0cd",
    "weight_sha256": "cd2a512003e2f9f3cd3c32a9c3573f820bb28c940f73c57b1ddaa983d9223eba",
    "selected_layers": [3, 10, 17, 24],
    "weight_scope": "SwiGLU gate_proj/up_proj/down_proj only",
}
EXPECTED_PROBE = {
    "repo_id": "HuggingFaceFW/fineweb-2",
    "config": "arb_Arab",
    "split": "train",
    "revision": "af9c13333eb981300149d5ca60a8e9d659b276b9",
}
EXPECTED_COVERAGE = {"train": 607625, "validation": 23137, "test": 23326}
EXPECTED_SPLIT_SHA256 = {
    "train": "d499968cdd5e1869ae7b5d9866261e8aad8fe091ad9096b13067bfb6a83f9205",
    "validation": "33a4a2ec1ec0ecd1651158b913fac61ec913c543720b827fde7e2a453e385a9b",
    "test": "0e0fb0c04a7c0da7c14d195e3883c85259b2638cf3b0b6dbefe14fb7d33a0c22",
}


def _get_json(url: str, token: str) -> dict[str, Any]:
    request = Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urlopen(request, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("GitHub API returned a non-object payload")
    return payload


def verify_candidate_initialization_artifact(
    repository: str,
    run_id: str | int,
    token: str,
) -> dict[str, Any]:
    """Verify the exact completed V3 workflow run, candidate-audit jobs and retained artifact."""
    if repository != EXPECTED_REPOSITORY:
        raise ValueError(f"initialization artifact repository must be {EXPECTED_REPOSITORY}")
    if isinstance(run_id, bool) or not re.fullmatch(r"[0-9]+", str(run_id)):
        raise ValueError("candidate initialization run id must be a positive integer")
    if int(run_id) != EXPECTED_RUN_ID:
        raise ValueError("candidate initialization must use the already audited immutable run")
    if not isinstance(token, str) or not token.strip():
        raise ValueError("a GitHub Actions read token is required")

    run = _get_json(f"{API_ROOT}/{repository}/actions/runs/{EXPECTED_RUN_ID}", token)
    expected_run = {
        "id": EXPECTED_RUN_ID,
        "workflow_id": EXPECTED_WORKFLOW_ID,
        "path": EXPECTED_WORKFLOW_PATH,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "head_branch": EXPECTED_BRANCH,
        "head_sha": EXPECTED_HEAD_SHA,
    }
    for field, expected in expected_run.items():
        if run.get(field) != expected:
            raise ValueError(f"candidate initialization run has an invalid {field}: {run.get(field)!r}")
    head_commit = run.get("head_commit")
    if (
        not isinstance(head_commit, dict)
        or head_commit.get("id") != EXPECTED_HEAD_SHA
        or not isinstance(head_commit.get("message"), str)
        or EXPECTED_PUSH_TAG not in head_commit["message"]
    ):
        raise ValueError("candidate initialization run is not bound to its explicit audit tag")

    jobs_payload = _get_json(
        f"{API_ROOT}/{repository}/actions/runs/{EXPECTED_RUN_ID}/jobs?per_page=100",
        token,
    )
    jobs = jobs_payload.get("jobs")
    if not isinstance(jobs, list):
        raise ValueError("candidate initialization run did not return its job list")

    def require_job(name: str, expected_id: int) -> dict[str, Any]:
        matches = [item for item in jobs if item.get("name") == name]
        if len(matches) != 1:
            raise ValueError(f"candidate initialization run must contain exactly one {name!r} job")
        item = matches[0]
        if (
            item.get("id") != expected_id
            or item.get("status") != "completed"
            or item.get("conclusion") != "success"
        ):
            raise ValueError(f"required candidate initialization job did not pass: {name}")
        return item

    verify_job = require_job(EXPECTED_VERIFY_JOB, EXPECTED_VERIFY_JOB_ID)
    initialization_job = require_job(EXPECTED_INITIALIZATION_JOB, EXPECTED_INITIALIZATION_JOB_ID)

    artifacts_payload = _get_json(
        f"{API_ROOT}/{repository}/actions/runs/{EXPECTED_RUN_ID}/artifacts?per_page=100",
        token,
    )
    artifacts = artifacts_payload.get("artifacts")
    if not isinstance(artifacts, list):
        raise ValueError("candidate initialization run did not return its artifacts")
    matches = [
        item for item in artifacts
        if item.get("id") == EXPECTED_ARTIFACT_ID and item.get("name") == EXPECTED_ARTIFACT_NAME
    ]
    if len(matches) != 1:
        raise ValueError("the pinned donor initialization checkpoint artifact is missing or ambiguous")
    artifact = matches[0]
    if (
        artifact.get("size_in_bytes") != EXPECTED_ARTIFACT_SIZE
        or artifact.get("digest") != EXPECTED_ARTIFACT_DIGEST
        or artifact.get("expired") is not False
        or not isinstance(artifact.get("workflow_run"), dict)
        or artifact["workflow_run"].get("id") != EXPECTED_RUN_ID
    ):
        raise ValueError("the pinned donor initialization checkpoint artifact metadata changed")

    return {
        "format_version": 1,
        "repository": repository,
        "run_id": EXPECTED_RUN_ID,
        "workflow_id": EXPECTED_WORKFLOW_ID,
        "workflow_path": EXPECTED_WORKFLOW_PATH,
        "event": "push",
        "trigger_tag": EXPECTED_PUSH_TAG,
        "run_status": "completed",
        "run_conclusion": "success",
        "head_branch": EXPECTED_BRANCH,
        "head_sha": EXPECTED_HEAD_SHA,
        "verify_job_id": verify_job["id"],
        "initialization_job_id": initialization_job["id"],
        "artifact_id": EXPECTED_ARTIFACT_ID,
        "artifact_name": EXPECTED_ARTIFACT_NAME,
        "artifact_size_bytes": EXPECTED_ARTIFACT_SIZE,
        "artifact_digest": EXPECTED_ARTIFACT_DIGEST,
        "artifact_expired": False,
        "checkpoint_sha256": EXPECTED_CHECKPOINT_SHA256,
        "checkpoint_bytes": EXPECTED_CHECKPOINT_BYTES,
        "checkpoint_report_sha256": EXPECTED_REPORT_SHA256,
        "candidate_weights_sha256": EXPECTED_CANDIDATE_SHA256,
        "config_sha256": EXPECTED_CONFIG_SHA256,
        "manifest_sha256": EXPECTED_MANIFEST_SHA256,
        "conversion_report_sha256": EXPECTED_CONVERSION_REPORT_SHA256,
        "tokenizer_sha256": EXPECTED_TOKENIZER_SHA256,
        "training_request_sha256": EXPECTED_TRAINING_REQUEST_SHA256,
    }


def verify_candidate_initialization_report(
    report: dict[str, Any],
    metadata: dict[str, Any],
) -> None:
    """Verify the extracted step-zero report before passing its checkpoint to the trainer."""
    if not isinstance(report, dict) or not isinstance(metadata, dict):
        raise ValueError("candidate initialization report and metadata must be JSON objects")
    required_metadata = {
        "format_version": 1,
        "repository": EXPECTED_REPOSITORY,
        "run_id": EXPECTED_RUN_ID,
        "workflow_id": EXPECTED_WORKFLOW_ID,
        "workflow_path": EXPECTED_WORKFLOW_PATH,
        "event": "push",
        "trigger_tag": EXPECTED_PUSH_TAG,
        "run_status": "completed",
        "run_conclusion": "success",
        "head_branch": EXPECTED_BRANCH,
        "head_sha": EXPECTED_HEAD_SHA,
        "verify_job_id": EXPECTED_VERIFY_JOB_ID,
        "initialization_job_id": EXPECTED_INITIALIZATION_JOB_ID,
        "artifact_id": EXPECTED_ARTIFACT_ID,
        "artifact_name": EXPECTED_ARTIFACT_NAME,
        "artifact_size_bytes": EXPECTED_ARTIFACT_SIZE,
        "artifact_digest": EXPECTED_ARTIFACT_DIGEST,
        "artifact_expired": False,
    }
    for field, expected in required_metadata.items():
        if metadata.get(field) != expected:
            raise ValueError(f"candidate initialization metadata has an invalid {field}")
    expected_report = {
        "status": "passed",
        "audit_kind": "real_artifact_step_zero_checkpoint_save_restore",
        "architecture_family": "onecore-v3",
        "architecture_version": "onecore-v3-corrected-spec-3",
        "config_sha256": EXPECTED_CONFIG_SHA256,
        "manifest_sha256": EXPECTED_MANIFEST_SHA256,
        "conversion_report_sha256": EXPECTED_CONVERSION_REPORT_SHA256,
        "tokenizer_sha256": EXPECTED_TOKENIZER_SHA256,
        "tokenizer_artifact_sha256": EXPECTED_TOKENIZER_SHA256,
        "global_step": 0,
        "optimizer_updates": 0,
        "optimizer_state_entries": 0,
        "scheduler_type": "LambdaLR",
        "checkpoint_file_retained": True,
        "checkpoint_sha256": EXPECTED_CHECKPOINT_SHA256,
        "checkpoint_bytes": EXPECTED_CHECKPOINT_BYTES,
        "initialization_kind": "donor_derived_calibrated_mlp",
        "initialization_seed": 20261124,
        "training_request_sha256": EXPECTED_TRAINING_REQUEST_SHA256,
        "candidate_weights_sha256": EXPECTED_CANDIDATE_SHA256,
        "quality_certified": False,
        "preliminary_graft_screen_passed": True,
        "validated_media_asset_hashes": 20607,
        "accepted_external_records": 654088,
        "media_assets_downloaded": 0,
        "loader_cursor_round_trip": True,
        "model_optimizer_scheduler_restored": True,
        "python_numpy_torch_rng_restored": True,
    }
    for field, expected in expected_report.items():
        if report.get(field) != expected:
            raise ValueError(f"candidate initialization report has an invalid {field}: {report.get(field)!r}")
    if report.get("config_sha256") != V3Config().fingerprint:
        raise ValueError("candidate initialization config fingerprint does not match corrected-spec-3")
    if report.get("candidate_weights_sha256") != metadata["candidate_weights_sha256"]:
        raise ValueError("candidate file SHA-256 does not match the audited artifact metadata")
    if report.get("checkpoint_sha256") != metadata["checkpoint_sha256"]:
        raise ValueError("step-zero checkpoint SHA-256 does not match the audited artifact metadata")
    if report.get("initialization_seed") != 20261124 or report.get("training_request_sha256") != EXPECTED_TRAINING_REQUEST_SHA256:
        raise ValueError("candidate checkpoint random initialization does not match the canonical V3 training request")

    donor = report.get("donor_lineage")
    if donor != EXPECTED_DONOR:
        raise ValueError("candidate donor lineage does not match the pinned Qwen3 source")
    parent = report.get("parent_lineage")
    initialization = parent.get("initialization") if isinstance(parent, dict) else None
    if (
        not isinstance(initialization, dict)
        or initialization.get("kind") != "donor_derived_calibrated_mlp"
        or initialization.get("candidate_sha256") != EXPECTED_CANDIDATE_SHA256
        or initialization.get("approved_for_training") is not False
        or initialization.get("whole_model_quality_certified") is not False
        or initialization.get("donor") != EXPECTED_DONOR
    ):
        raise ValueError("step-zero checkpoint does not preserve the audited donor initialization lineage")
    if not isinstance(report.get("candidate_tensor_sha256"), dict):
        raise ValueError("candidate checkpoint report is missing per-tensor SHA-256 lineage")
    if (
        not isinstance(parent, dict)
        or parent.get("run_id") != str(EXPECTED_RUN_ID)
        or parent.get("session") != 1
        or parent.get("parent_checkpoint_sha256") is not None
    ):
        raise ValueError("candidate checkpoint is not the exact initial step-zero lineage")

    families = {"text", "tool", "image", "audio", "video"}
    cursors = report.get("family_cursors")
    if not isinstance(cursors, dict) or set(cursors) != families:
        raise ValueError("candidate initialization must contain all five family cursors")
    for family, cursor in cursors.items():
        if not isinstance(cursor, dict) or type(cursor.get("rows_consumed")) is not int or cursor["rows_consumed"] != 0:
            raise ValueError(f"candidate initialization cursor advanced before training: {family}")

    manifest_files = report.get("manifest_files")
    if not isinstance(manifest_files, dict) or set(manifest_files) != {"train", "validation", "test"}:
        raise ValueError("candidate initialization report is missing the pinned manifest split records")
    for split, records in EXPECTED_COVERAGE.items():
        item = manifest_files[split]
        if (
            not isinstance(item, dict)
            or type(item.get("records")) is not int
            or item["records"] != records
            or item.get("sha256") != EXPECTED_SPLIT_SHA256[split]
        ):
            raise ValueError(f"candidate initialization {split} manifest differs from the pinned corpus")


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Verify the exact existing OneCore V3 donor-derived step-zero initialization artifact."
    )
    parser.add_argument("--repo", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    metadata = verify_candidate_initialization_artifact(args.repo, args.run_id, token or "")
    output = Path(args.output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a", encoding="utf-8") as stream:
        stream.write(f"artifact_name={metadata['artifact_name']}\n")
        stream.write(f"artifact_id={metadata['artifact_id']}\n")
        stream.write(f"artifact_digest={metadata['artifact_digest']}\n")
        stream.write(f"artifact_size_bytes={metadata['artifact_size_bytes']}\n")
        stream.write(f"checkpoint_sha256={metadata['checkpoint_sha256']}\n")
        stream.write(f"candidate_weights_sha256={metadata['candidate_weights_sha256']}\n")
        stream.write(f"training_request_sha256={metadata['training_request_sha256']}\n")
    print(json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
