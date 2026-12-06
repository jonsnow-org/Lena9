"""Fail-closed binding for dynamically produced OneCore V3 donor-cycle checkpoints."""
from __future__ import annotations

import argparse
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
EXPECTED_BRANCH = "main"
EXPECTED_BRANCHES = ("main", "research/onecore-v3-implementation")
EXPECTED_VERIFY_JOB = "Verify the only OneCore model, architecture and tests"
EXPECTED_DONOR_JOB = "Decompose and automatically select donor SwiGLU candidates"
EXPECTED_RESOURCE_JOB = "Measure V3 CPU memory and throughput from existing artifacts"
EXPECTED_INITIALIZATION_JOB = "Audit automatically selected donor-cycle candidate and retain step-zero checkpoint"
EXPECTED_INITIALIZATION_PREFIX = "onecore-v3-donor-initialization-checkpoint-"
EXPECTED_DONOR_PREFIX = "onecore-v3-donor-decomposition-"
EXPECTED_RESOURCE_PREFIX = "onecore-v3-resource-benchmark-"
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
EXPECTED_MANIFEST_SHA256 = "aa4e835b895c6f6b135fd1798ac8cc10026bd21078cd53ef7327715bb4753af0"
EXPECTED_CONVERSION_REPORT_SHA256 = "5976ad7f5e3149a31bd1da67308bf228cf0afb31ba970e00481dda04b1f73941"
EXPECTED_TOKENIZER_SHA256 = "569f1b61e017dcf5c8ba9fef22a8002cc48d5ea3c26504bdae83f53834d00e76"
EXPECTED_TRAINING_REQUEST_SHA256 = "9426fbb26a631288ed46f23c3a2c0b42e986519b64b9f3005c80307219a9a7f9"
EXPECTED_INITIALIZATION_SEED = 20261124
EXPECTED_EXTERNAL_RECORDS = 654088
EXPECTED_MEDIA_ASSET_HASHES = 20607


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


def _require_successful_job(jobs: list[dict[str, Any]], name: str) -> dict[str, Any]:
    matches = [item for item in jobs if item.get("name") == name]
    if len(matches) != 1:
        raise ValueError(f"donor initialization run must contain exactly one {name!r} job")
    job = matches[0]
    if job.get("status") != "completed" or job.get("conclusion") != "success":
        raise ValueError(f"required donor initialization job did not pass: {name}")
    return job


def _require_run_artifact(
    artifacts: list[dict[str, Any]],
    *,
    run_id: int,
    name: str,
) -> dict[str, Any]:
    matches = [item for item in artifacts if item.get("name") == name]
    if len(matches) != 1:
        raise ValueError(f"donor initialization run must publish exactly one {name!r} artifact")
    artifact = matches[0]
    if artifact.get("expired") is not False:
        raise ValueError(f"required artifact is expired or has unknown expiry state: {name}")
    if isinstance(artifact.get("id"), bool) or not isinstance(artifact.get("id"), int) or artifact["id"] <= 0:
        raise ValueError(f"required artifact has an invalid id: {name}")
    if isinstance(artifact.get("size_in_bytes"), bool) or not isinstance(artifact.get("size_in_bytes"), int) or artifact["size_in_bytes"] <= 0:
        raise ValueError(f"required artifact is empty or has an invalid size: {name}")
    if not isinstance(artifact.get("digest"), str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", artifact["digest"]) or artifact["digest"] == "sha256:" + "0" * 64:
        raise ValueError(f"required artifact has no valid SHA-256 digest: {name}")
    if not isinstance(artifact.get("workflow_run"), dict) or artifact["workflow_run"].get("id") != run_id:
        raise ValueError(f"required artifact does not belong to the selected workflow run: {name}")
    return artifact


def verify_candidate_initialization_artifact(
    repository: str,
    run_id: str | int,
    token: str,
) -> dict[str, Any]:
    """Verify the successful CI run, all prerequisite jobs and the three run-bound artifacts."""
    if repository != EXPECTED_REPOSITORY:
        raise ValueError(f"initialization artifact repository must be {EXPECTED_REPOSITORY}")
    if isinstance(run_id, bool) or not re.fullmatch(r"[0-9]+", str(run_id)):
        raise ValueError("candidate initialization run id must be a positive integer")
    numeric_run_id = int(run_id)
    if numeric_run_id <= 0:
        raise ValueError("candidate initialization run id must be a positive integer")
    if not isinstance(token, str) or not token.strip():
        raise ValueError("a GitHub Actions read token is required")

    run = _get_json(f"{API_ROOT}/{repository}/actions/runs/{numeric_run_id}", token)
    expected_run = {
        "id": numeric_run_id,
        "workflow_id": EXPECTED_WORKFLOW_ID,
        "path": EXPECTED_WORKFLOW_PATH,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        # head_branch checked against EXPECTED_BRANCHES
    }
    for field, expected in expected_run.items():
        if run.get(field) != expected:
            raise ValueError(f"candidate initialization run has an invalid {field}: {run.get(field)!r}")
    if run.get("head_branch") not in EXPECTED_BRANCHES:
            raise ValueError(f"candidate initialization run has an invalid head_branch: {run.get('head_branch')!r}")
        head_sha = run.get("head_sha")
    if not isinstance(head_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        raise ValueError("candidate initialization run is missing a valid head commit SHA")
    head_commit = run.get("head_commit")
    message = head_commit.get("message") if isinstance(head_commit, dict) else None
    if (
        not isinstance(head_commit, dict)
        or head_commit.get("id") != head_sha
        or not isinstance(message, str)
        or "[run-v3-donor-decomposition]" not in message
        or "[run-v3-resource-benchmark]" not in message
    ):
        raise ValueError("candidate initialization run is not bound to the explicit paired donor/resource trigger")

    jobs_payload = _get_json(
        f"{API_ROOT}/{repository}/actions/runs/{numeric_run_id}/jobs?per_page=100",
        token,
    )
    jobs = jobs_payload.get("jobs")
    if not isinstance(jobs, list):
        raise ValueError("candidate initialization run did not return its job list")
    verify_job = _require_successful_job(jobs, EXPECTED_VERIFY_JOB)
    donor_job = _require_successful_job(jobs, EXPECTED_DONOR_JOB)
    resource_job = _require_successful_job(jobs, EXPECTED_RESOURCE_JOB)
    initialization_job = _require_successful_job(jobs, EXPECTED_INITIALIZATION_JOB)

    artifacts_payload = _get_json(
        f"{API_ROOT}/{repository}/actions/runs/{numeric_run_id}/artifacts?per_page=100",
        token,
    )
    artifacts = artifacts_payload.get("artifacts")
    if not isinstance(artifacts, list):
        raise ValueError("candidate initialization run did not return its artifact list")
    initialization_artifact = _require_run_artifact(
        artifacts, run_id=numeric_run_id,
        name=f"{EXPECTED_INITIALIZATION_PREFIX}{numeric_run_id}",
    )
    donor_artifact = _require_run_artifact(
        artifacts, run_id=numeric_run_id,
        name=f"{EXPECTED_DONOR_PREFIX}{numeric_run_id}",
    )
    resource_artifact = _require_run_artifact(
        artifacts, run_id=numeric_run_id,
        name=f"{EXPECTED_RESOURCE_PREFIX}{numeric_run_id}",
    )

    return {
        "format_version": 2,
        "repository": repository,
        "run_id": numeric_run_id,
        "workflow_id": EXPECTED_WORKFLOW_ID,
        "workflow_path": EXPECTED_WORKFLOW_PATH,
        "event": "push",
        "trigger_tags": ["[run-v3-donor-decomposition]", "[run-v3-resource-benchmark]"],
        "run_status": "completed",
        "run_conclusion": "success",
        "head_branch": run["head_branch"],
        "head_sha": head_sha,
        "verify_job_id": verify_job["id"],
        "donor_job_id": donor_job["id"],
        "resource_job_id": resource_job["id"],
        "initialization_job_id": initialization_job["id"],
        "artifact_id": initialization_artifact["id"],
        "artifact_name": initialization_artifact["name"],
        "artifact_size_bytes": initialization_artifact["size_in_bytes"],
        "artifact_digest": initialization_artifact["digest"],
        "artifact_expired": False,
        "donor_artifact_id": donor_artifact["id"],
        "donor_artifact_digest": donor_artifact["digest"],
        "resource_artifact_id": resource_artifact["id"],
        "resource_artifact_digest": resource_artifact["digest"],
    }


def _require_sha256(value: Any, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError(f"candidate initialization report has an invalid {field} SHA-256")
    return value


def verify_candidate_initialization_report(
    report: dict[str, Any],
    metadata: dict[str, Any],
) -> None:
    """Verify the extracted step-zero report before passing its checkpoint to the trainer."""
    if not isinstance(report, dict) or not isinstance(metadata, dict):
        raise ValueError("candidate initialization report and metadata must be JSON objects")
    required_metadata = {
        "format_version": 2,
        "repository": EXPECTED_REPOSITORY,
        "workflow_id": EXPECTED_WORKFLOW_ID,
        "workflow_path": EXPECTED_WORKFLOW_PATH,
        "event": "push",
        "trigger_tags": ["[run-v3-donor-decomposition]", "[run-v3-resource-benchmark]"],
        "run_status": "completed",
        "run_conclusion": "success",
        # head_branch checked against EXPECTED_BRANCHES
        "artifact_name": f"{EXPECTED_INITIALIZATION_PREFIX}{metadata.get('run_id')}",
        "artifact_expired": False,
    }
    for field, expected in required_metadata.items():
        if metadata.get(field) != expected:
            raise ValueError(f"candidate initialization metadata has an invalid {field}")
    if metadata.get("head_branch") not in EXPECTED_BRANCHES:
            raise ValueError("candidate initialization metadata has an invalid head_branch")
        if isinstance(metadata.get("run_id"), bool) or not isinstance(metadata.get("run_id"), int) or metadata["run_id"] <= 0:
        raise ValueError("candidate initialization metadata has an invalid run_id")
    if not isinstance(metadata.get("head_sha"), str) or not re.fullmatch(r"[0-9a-f]{40}", metadata["head_sha"]):
        raise ValueError("candidate initialization metadata has an invalid head SHA")
    if isinstance(metadata.get("artifact_id"), bool) or not isinstance(metadata.get("artifact_id"), int) or metadata["artifact_id"] <= 0:
        raise ValueError("candidate initialization metadata has an invalid artifact id")
    if isinstance(metadata.get("artifact_size_bytes"), bool) or not isinstance(metadata.get("artifact_size_bytes"), int) or metadata["artifact_size_bytes"] <= 0:
        raise ValueError("candidate initialization metadata has an invalid artifact size")
    if not isinstance(metadata.get("artifact_digest"), str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", metadata["artifact_digest"]):
        raise ValueError("candidate initialization metadata has an invalid artifact digest")

    expected_report = {
        "status": "passed",
        "audit_kind": "real_artifact_step_zero_checkpoint_save_restore",
        "architecture_family": "onecore-v3",
        "architecture_version": "onecore-v3-corrected-spec-3",
        "config_sha256": V3Config().fingerprint,
        "manifest_sha256": EXPECTED_MANIFEST_SHA256,
        "conversion_report_sha256": EXPECTED_CONVERSION_REPORT_SHA256,
        "tokenizer_sha256": EXPECTED_TOKENIZER_SHA256,
        "tokenizer_artifact_sha256": EXPECTED_TOKENIZER_SHA256,
        "global_step": 0,
        "optimizer_updates": 0,
        "optimizer_state_entries": 0,
        "scheduler_type": "LambdaLR",
        "checkpoint_file_retained": True,
        "initialization_kind": "donor_derived_calibrated_mlp",
        "initialization_seed": EXPECTED_INITIALIZATION_SEED,
        "training_request_sha256": EXPECTED_TRAINING_REQUEST_SHA256,
        "quality_certified": False,
        "preliminary_graft_screen_passed": True,
        "validated_media_asset_hashes": EXPECTED_MEDIA_ASSET_HASHES,
        "accepted_external_records": EXPECTED_EXTERNAL_RECORDS,
        "media_assets_downloaded": 0,
        "loader_cursor_round_trip": True,
        "model_optimizer_scheduler_restored": True,
        "python_numpy_torch_rng_restored": True,
    }
    for field, expected in expected_report.items():
        if report.get(field) != expected:
            raise ValueError(f"candidate initialization report has an invalid {field}: {report.get(field)!r}")

    checkpoint_sha = _require_sha256(report.get("checkpoint_sha256"), "checkpoint")
    candidate_sha = _require_sha256(report.get("candidate_weights_sha256"), "candidate weights")
    if isinstance(report.get("checkpoint_bytes"), bool) or not isinstance(report.get("checkpoint_bytes"), int) or report["checkpoint_bytes"] <= 0:
        raise ValueError("candidate initialization report has an invalid checkpoint byte count")
    if isinstance(report.get("parent_lineage"), dict):
        parent = report["parent_lineage"]
    else:
        raise ValueError("candidate initialization report is missing checkpoint parent lineage")
    if (
        parent.get("run_id") != str(metadata["run_id"])
        or parent.get("session") != 1
        or parent.get("parent_checkpoint_sha256") is not None
    ):
        raise ValueError("candidate checkpoint is not the exact initial step-zero lineage")
    initialization = parent.get("initialization")
    if (
        not isinstance(initialization, dict)
        or initialization.get("kind") != "donor_derived_calibrated_mlp"
        or initialization.get("candidate_sha256") != candidate_sha
        or initialization.get("approved_for_training") is not False
        or initialization.get("whole_model_quality_certified") is not False
        or initialization.get("donor") != EXPECTED_DONOR
    ):
        raise ValueError("step-zero checkpoint does not preserve the audited donor initialization lineage")
    probe = initialization.get("probe")
    if not isinstance(probe, dict) or any(probe.get(k) != v for k, v in EXPECTED_PROBE.items()):
        raise ValueError("step-zero checkpoint does not preserve the pinned Arabic TRAIN probe lineage")
    if report.get("donor_lineage") != EXPECTED_DONOR:
        raise ValueError("candidate donor lineage does not match the pinned Qwen3 source")

    tensors = report.get("candidate_tensor_sha256")
    if not isinstance(tensors, dict) or set(tensors) != {"0", "1", "2", "3"}:
        raise ValueError("candidate checkpoint is missing its four per-block tensor hash records")
    for block, row in tensors.items():
        if not isinstance(row, dict) or set(row) != {"gate", "up", "down"}:
            raise ValueError(f"candidate checkpoint block {block} has invalid tensor hash fields")
        for name, digest in row.items():
            _require_sha256(digest, f"block {block} {name}")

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

    request_path = Path(__file__).resolve().parents[3] / "v3-training-request.json"
    request_sha = __import__("hashlib").sha256(request_path.read_bytes()).hexdigest()
    if report.get("training_request_sha256") != request_sha:
        raise ValueError("candidate checkpoint request fingerprint does not match the canonical training request")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify a dynamically produced OneCore V3 donor-cycle step-zero checkpoint artifact."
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
    print(json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
