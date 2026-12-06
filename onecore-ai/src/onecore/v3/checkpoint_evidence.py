"""Fail-closed provenance validation for the real-artifact V3 step-zero checkpoint audit."""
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
EXPECTED_AUDIT_JOB = "Audit step-zero V3 checkpoint save and restore against real artifacts"
EXPECTED_PUSH_TAG = "[run-v3-checkpoint-audit]"
ARTIFACT_PREFIX = "onecore-v3-checkpoint-audit-"
EXPECTED_TOKENIZER_SHA256 = "569f1b61e017dcf5c8ba9fef22a8002cc48d5ea3c26504bdae83f53834d00e76"
EXPECTED_CORPUS_ARTIFACT_ID = 14892594659
EXPECTED_ASSET_HASHES = 20607
EXPECTED_EXTERNAL_RECORDS = 654088
EXPECTED_COVERAGE = {"train": 607625, "validation": 23137, "test": 23326}
EXPECTED_MANIFEST_BUNDLE_SHA256 = "aa4e835b895c6f6b135fd1798ac8cc10026bd21078cd53ef7327715bb4753af0"
EXPECTED_CONVERSION_REPORT_SHA256 = "5976ad7f5e3149a31bd1da67308bf228cf0afb31ba970e00481dda04b1f73941"
EXPECTED_SPLIT_SHA256 = {
    "train": "d499968cdd5e1869ae7b5d9866261e8aad8fe091ad9096b13067bfb6a83f9205",
    "validation": "33a4a2ec1ec0ecd1651158b913fac61ec913c543720b827fde7e2a453e385a9b",
    "test": "0e0fb0c04a7c0da7c14d195e3883c85259b2638cf3b0b6dbefe14fb7d33a0c22",
}
EXPECTED_SOURCE_CURSOR_COUNT = 22


def _strict_json_value_matches(actual: Any, expected: Any) -> bool:
    """Compare JSON values without Python's bool/int equality coercion."""
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and set(actual) == set(expected)
            and all(
                _strict_json_value_matches(actual[key], value)
                for key, value in expected.items()
            )
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(
                _strict_json_value_matches(left, right)
                for left, right in zip(actual, expected)
            )
        )
    return type(actual) is type(expected) and actual == expected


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
        raise ValueError(f"GitHub API returned a non-object payload for {url}")
    return payload


def _successful_job(jobs: list[dict[str, Any]], name: str) -> dict[str, Any]:
    matches = [job for job in jobs if job.get("name") == name]
    if len(matches) != 1:
        raise ValueError(f"checkpoint audit run must contain exactly one {name!r} job")
    job = matches[0]
    if job.get("status") != "completed" or job.get("conclusion") != "success":
        raise ValueError(f"checkpoint audit job did not complete successfully: {name}")
    return job


def verify_checkpoint_audit_artifact(repo: str, run_id: str | int, token: str) -> dict[str, Any]:
    """Verify the exact OneCore CI run, both required jobs and immutable audit artifact."""
    if repo != EXPECTED_REPOSITORY:
        raise ValueError(f"checkpoint audit repository must be {EXPECTED_REPOSITORY}")
    if not isinstance(token, str) or not token.strip():
        raise ValueError("a GitHub Actions read token is required")
    if isinstance(run_id, bool) or not re.fullmatch(r"[0-9]+", str(run_id)):
        raise ValueError("checkpoint audit run id must be a positive integer")
    numeric_run_id = int(run_id)
    if numeric_run_id <= 0:
        raise ValueError("checkpoint audit run id must be a positive integer")

    run = _get_json(f"{API_ROOT}/{repo}/actions/runs/{numeric_run_id}", token)
    if run.get("id") != numeric_run_id:
        raise ValueError("GitHub returned a different checkpoint audit run id")
    expected = {
        "workflow_id": EXPECTED_WORKFLOW_ID,
        "path": EXPECTED_WORKFLOW_PATH,
        # head_branch checked against EXPECTED_BRANCHES
        "status": "completed",
        "conclusion": "success",
        "event": "push",
    }
    for field, value in expected.items():
        if run.get(field) != value:
            raise ValueError(f"checkpoint audit run has an invalid {field}: {run.get(field)!r}")
    if run.get("head_branch") not in EXPECTED_BRANCHES:
        raise ValueError(f"checkpoint audit run has an invalid head_branch: {run.get('head_branch')!r}")
    head_sha = run.get("head_sha")
    if not isinstance(head_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        raise ValueError("checkpoint audit run is missing a valid commit SHA")
    head_commit = run.get("head_commit")
    if (
        not isinstance(head_commit, dict)
        or head_commit.get("id") != head_sha
        or not isinstance(head_commit.get("message"), str)
        or EXPECTED_PUSH_TAG not in head_commit["message"]
    ):
        raise ValueError("checkpoint audit run is not bound to the explicit checkpoint-audit push tag")

    jobs_payload = _get_json(
        f"{API_ROOT}/{repo}/actions/runs/{numeric_run_id}/jobs?per_page=100", token
    )
    jobs = jobs_payload.get("jobs")
    if not isinstance(jobs, list):
        raise ValueError("GitHub did not return the checkpoint audit job list")
    verify_job = _successful_job(jobs, EXPECTED_VERIFY_JOB)
    audit_job = _successful_job(jobs, EXPECTED_AUDIT_JOB)

    artifacts_payload = _get_json(
        f"{API_ROOT}/{repo}/actions/runs/{numeric_run_id}/artifacts?per_page=100", token
    )
    artifacts = artifacts_payload.get("artifacts")
    if not isinstance(artifacts, list):
        raise ValueError("GitHub did not return the checkpoint audit artifact list")
    artifact_name = f"{ARTIFACT_PREFIX}{numeric_run_id}"
    matches = [item for item in artifacts if item.get("name") == artifact_name]
    if len(matches) != 1:
        raise ValueError(f"checkpoint audit run must publish exactly one {artifact_name!r}")
    artifact = matches[0]
    artifact_id, size, digest = artifact.get("id"), artifact.get("size_in_bytes"), artifact.get("digest")
    workflow_run = artifact.get("workflow_run")
    if artifact.get("expired") is not False:
        raise ValueError("checkpoint audit artifact is expired or its expiry state is unknown")
    if isinstance(artifact_id, bool) or not isinstance(artifact_id, int) or artifact_id <= 0:
        raise ValueError("checkpoint audit artifact id is invalid")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise ValueError("checkpoint audit artifact size is invalid")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("checkpoint audit artifact does not expose a valid SHA-256 digest")
    if not isinstance(workflow_run, dict) or workflow_run.get("id") != numeric_run_id:
        raise ValueError("checkpoint audit artifact is not owned by the selected workflow run")

    return {
        "format_version": 1,
        "repository": repo,
        "run_id": numeric_run_id,
        "workflow_id": EXPECTED_WORKFLOW_ID,
        "workflow_path": EXPECTED_WORKFLOW_PATH,
        "event": "push",
        "trigger_tag": EXPECTED_PUSH_TAG,
        "run_status": "completed",
        "run_conclusion": "success",
        "head_branch": run["head_branch"],
        "head_sha": head_sha,
        "verify_job_id": verify_job.get("id"),
        "audit_job_id": audit_job.get("id"),
        "artifact_id": artifact_id,
        "artifact_name": artifact_name,
        "artifact_size_bytes": size,
        "artifact_digest": digest,
        "artifact_expired": False,
    }


def verify_checkpoint_audit_report(report: dict[str, Any], metadata: dict[str, Any]) -> None:
    """Reject partial, stale, non-V3, or non-zero-step checkpoint audit evidence."""
    if not isinstance(report, dict) or not isinstance(metadata, dict):
        raise ValueError("checkpoint audit report and verified metadata must be JSON objects")
    expected_metadata = {
        "format_version": 1,
        "repository": EXPECTED_REPOSITORY,
        "workflow_id": EXPECTED_WORKFLOW_ID,
        "workflow_path": EXPECTED_WORKFLOW_PATH,
        # head_branch checked against EXPECTED_BRANCHES
        "run_status": "completed",
        "run_conclusion": "success",
        "event": "push",
        "trigger_tag": EXPECTED_PUSH_TAG,
        "artifact_expired": False,
    }
    for field, expected in expected_metadata.items():
        if not _strict_json_value_matches(metadata.get(field), expected):
            raise ValueError(f"verified checkpoint audit metadata has an invalid {field}")
    if metadata.get("head_branch") not in EXPECTED_BRANCHES:
        raise ValueError("verified checkpoint audit metadata has an invalid head_branch")
    run_id = metadata.get("run_id")
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
        raise ValueError("verified checkpoint audit metadata has an invalid run id")
    if metadata.get("artifact_name") != f"{ARTIFACT_PREFIX}{run_id}":
        raise ValueError("verified checkpoint audit artifact name is not bound to the selected run")
    artifact_id = metadata.get("artifact_id")
    artifact_digest = metadata.get("artifact_digest")
    if isinstance(artifact_id, bool) or not isinstance(artifact_id, int) or artifact_id <= 0:
        raise ValueError("verified checkpoint audit artifact id is invalid")
    if not isinstance(artifact_digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", artifact_digest):
        raise ValueError("verified checkpoint audit artifact digest is invalid")

    expected_report = {
        "status": "passed",
        "audit_kind": "real_artifact_step_zero_checkpoint_save_restore",
        "repository": EXPECTED_REPOSITORY,
        "architecture_family": "onecore-v3",
        "architecture_version": "onecore-v3-corrected-spec-3",
        "global_step": 0,
        "optimizer_updates": 0,
        "optimizer_state_entries": 0,
        "scheduler_type": "LambdaLR",
        "checkpoint_file_retained": False,
        "quality_certified": False,
        "corpus_artifact_id": EXPECTED_CORPUS_ARTIFACT_ID,
        "accepted_external_records": EXPECTED_EXTERNAL_RECORDS,
        "validated_media_asset_hashes": EXPECTED_ASSET_HASHES,
        "media_assets_downloaded": 0,
        "loader_cursor_round_trip": True,
        "model_optimizer_scheduler_restored": True,
        "python_numpy_torch_rng_restored": True,
    }
    for field, expected in expected_report.items():
        if not _strict_json_value_matches(report.get(field), expected):
            raise ValueError(f"checkpoint audit report has an invalid {field}: {report.get(field)!r}")

    if report.get("config_sha256") != V3Config().fingerprint:
        raise ValueError("checkpoint audit config fingerprint does not match corrected-spec-3")
    if report.get("manifest_sha256") != EXPECTED_MANIFEST_BUNDLE_SHA256:
        raise ValueError("checkpoint audit manifest bundle SHA-256 does not match the pinned corpus")
    if report.get("conversion_report_sha256") != EXPECTED_CONVERSION_REPORT_SHA256:
        raise ValueError("checkpoint audit conversion report SHA-256 does not match the pinned corpus")
    for field in ("checkpoint_sha256", "manifest_sha256", "conversion_report_sha256", "tokenizer_sha256"):
        value = report.get(field)
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError(f"checkpoint audit report has an invalid {field}")
    if report.get("tokenizer_sha256") != EXPECTED_TOKENIZER_SHA256:
        raise ValueError("checkpoint audit report tokenizer_sha256 does not match the pinned corrected-spec tokenizer")
    if report.get("tokenizer_artifact_sha256") != EXPECTED_TOKENIZER_SHA256:
        raise ValueError("checkpoint audit tokenizer artifact digest does not match the pinned tokenizer")
    expected_tokenizer_evidence = {
        "vocab_size": 32000,
        "external_train_text_records": 591525,
        "validation_or_test_rows_used": 0,
        "v2_tokenizer_imported": False,
    }
    if not _strict_json_value_matches(report.get("tokenizer_evidence"), expected_tokenizer_evidence):
        raise ValueError("checkpoint audit tokenizer provenance is incomplete or changed")

    families = {"text", "tool", "image", "audio", "video"}
    cursors = report.get("family_cursors")
    if not isinstance(cursors, dict) or set(cursors) != families:
        raise ValueError("checkpoint audit must preserve all five initial family cursors")
    for family, cursor in cursors.items():
        rows_consumed = cursor.get("rows_consumed") if isinstance(cursor, dict) else None
        if type(rows_consumed) is not int or rows_consumed != 0:
            raise ValueError(f"checkpoint audit family cursor advanced before training: {family}")

    manifest_files = report.get("manifest_files")
    if not isinstance(manifest_files, dict) or set(manifest_files) != {"train", "validation", "test"}:
        raise ValueError("checkpoint audit is missing one or more immutable dataset splits")
    for split, count in EXPECTED_COVERAGE.items():
        item = manifest_files[split]
        if (
            not isinstance(item, dict)
            or type(item.get("records")) is not int
            or item.get("records") != count
        ):
            raise ValueError(f"checkpoint audit {split} manifest coverage changed")
        if isinstance(item.get("bytes"), bool) or not isinstance(item.get("bytes"), int) or item["bytes"] <= 0:
            raise ValueError(f"checkpoint audit {split} manifest byte size is invalid")
        if not isinstance(item.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]):
            raise ValueError(f"checkpoint audit {split} manifest digest is invalid")
        if item["sha256"] != EXPECTED_SPLIT_SHA256[split]:
            raise ValueError(f"checkpoint audit {split} manifest SHA-256 does not match the pinned corpus")

    lineage = report.get("parent_lineage")
    if (
        not isinstance(lineage, dict)
        or type(lineage.get("run_id")) is not str
        or lineage.get("run_id") != str(run_id)
        or type(lineage.get("session")) is not int
        or lineage.get("session") != 1
        or lineage.get("parent_checkpoint_sha256") is not None
    ):
        raise ValueError("checkpoint audit parent lineage is not bound to the selected step-zero run")
    source_cursor_count = report.get("source_cursor_count")
    checkpoint_bytes = report.get("checkpoint_bytes")
    if type(source_cursor_count) is not int or source_cursor_count != EXPECTED_SOURCE_CURSOR_COUNT:
        raise ValueError("checkpoint audit source cursor count does not match the pinned corpus")
    if type(checkpoint_bytes) is not int or checkpoint_bytes <= 0:
        raise ValueError("checkpoint audit checkpoint byte count is invalid")


def verify_training_gate_alignment(
    resource_report: dict[str, Any], checkpoint_report: dict[str, Any],
) -> None:
    """Require the CPU benchmark and step-zero audit to describe the same model and corpus."""
    if not isinstance(resource_report, dict) or not isinstance(checkpoint_report, dict):
        raise ValueError("resource and checkpoint gate reports must be JSON objects")
    resource_model = resource_report.get("model_report")
    loader = resource_report.get("data_loader_benchmark")
    manifests = checkpoint_report.get("manifest_files")
    if not isinstance(resource_model, dict) or not isinstance(loader, dict) or not isinstance(manifests, dict):
        raise ValueError("resource/checkpoint reports are missing model, loader or manifest evidence")
    comparisons = {
        "config_sha256": (resource_report.get("config_sha256"), checkpoint_report.get("config_sha256")),
        "manifest bundle SHA-256": (resource_report.get("manifest_bundle_sha256"), checkpoint_report.get("manifest_sha256")),
        "conversion report SHA-256": (resource_report.get("conversion_report_sha256"), checkpoint_report.get("conversion_report_sha256")),
        "train manifest SHA-256": (resource_report.get("train_manifest_sha256"), manifests.get("train", {}).get("sha256")),
        "tokenizer SHA-256": (loader.get("tokenizer_sha256"), checkpoint_report.get("tokenizer_sha256")),
        "architecture version": (resource_model.get("architecture_version"), checkpoint_report.get("architecture_version")),
    }
    for label, (resource_value, checkpoint_value) in comparisons.items():
        if not resource_value or resource_value != checkpoint_value:
            raise ValueError(f"resource and checkpoint gate evidence disagree on {label}")
    resource_updates = resource_report.get("optimizer_updates")
    loader_updates = loader.get("optimizer_updates")
    if (
        type(resource_updates) is not int
        or resource_updates != 0
        or type(loader_updates) is not int
        or loader_updates != 0
    ):
        raise ValueError("resource gate must remain a zero-optimizer-update benchmark")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify an explicitly tagged OneCore V3 step-zero checkpoint audit artifact"
    )
    parser.add_argument("--repo", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    metadata = verify_checkpoint_audit_artifact(args.repo, args.run_id, token or "")
    output = Path(args.output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as stream:
            stream.write(f"artifact_name={metadata['artifact_name']}\n")
            stream.write(f"artifact_id={metadata['artifact_id']}\n")
            stream.write(f"artifact_digest={metadata['artifact_digest']}\n")
            stream.write(f"artifact_size_bytes={metadata['artifact_size_bytes']}\n")
            stream.write(f"audit_head_sha={metadata['head_sha']}\n")
    print(json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
