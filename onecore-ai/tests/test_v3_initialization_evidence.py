from copy import deepcopy

import pytest

from onecore.v3 import initialization_evidence as evidence


RUN_ID = 7123456789
HEAD_SHA = "a" * 40
ARTIFACT_DIGEST = "sha256:" + "b" * 64


def _api_fixture():
    names = [
        evidence.EXPECTED_VERIFY_JOB,
        evidence.EXPECTED_DONOR_JOB,
        evidence.EXPECTED_RESOURCE_JOB,
        evidence.EXPECTED_INITIALIZATION_JOB,
    ]
    return {
        "run": {
            "id": RUN_ID,
            "workflow_id": evidence.EXPECTED_WORKFLOW_ID,
            "path": evidence.EXPECTED_WORKFLOW_PATH,
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "head_branch": evidence.EXPECTED_BRANCH,
            "head_sha": HEAD_SHA,
            "head_commit": {
                "id": HEAD_SHA,
                "message": "auto pipeline [run-v3-donor-decomposition] [run-v3-resource-benchmark]",
            },
        },
        "jobs": [
            {"id": 100 + index, "name": name, "status": "completed", "conclusion": "success"}
            for index, name in enumerate(names)
        ],
        "artifacts": [
            {
                "id": artifact_id,
                "name": prefix + str(RUN_ID),
                "size_in_bytes": 1024 + artifact_id,
                "digest": "sha256:" + (hex(artifact_id)[2:].zfill(64))[-64:],
                "expired": False,
                "workflow_run": {"id": RUN_ID},
            }
            for artifact_id, prefix in (
                (201, evidence.EXPECTED_INITIALIZATION_PREFIX),
                (202, evidence.EXPECTED_DONOR_PREFIX),
                (203, evidence.EXPECTED_RESOURCE_PREFIX),
            )
        ],
    }


def _install_api(monkeypatch, payload):
    base = f"{evidence.API_ROOT}/{evidence.EXPECTED_REPOSITORY}/actions/runs/{RUN_ID}"

    def fake_get(url, token):
        assert token == "read-token"
        if url == base:
            return deepcopy(payload["run"])
        if url == base + "/jobs?per_page=100":
            return {"jobs": deepcopy(payload["jobs"])}
        if url == base + "/artifacts?per_page=100":
            return {"artifacts": deepcopy(payload["artifacts"])}
        raise AssertionError(f"unexpected GitHub URL: {url}")

    monkeypatch.setattr(evidence, "_get_json", fake_get)


def _report(metadata):
    candidate_sha = "c" * 64
    checkpoint_sha = "d" * 64
    initialization = {
        "kind": "donor_derived_calibrated_mlp",
        "candidate_sha256": candidate_sha,
        "approved_for_training": False,
        "whole_model_quality_certified": False,
        "donor": deepcopy(evidence.EXPECTED_DONOR),
        "probe": deepcopy(evidence.EXPECTED_PROBE),
    }
    manifests = {
        split: {
            "records": count,
            "bytes": 4096,
            "sha256": evidence.EXPECTED_SPLIT_SHA256[split],
        }
        for split, count in evidence.EXPECTED_COVERAGE.items()
    }
    return {
        "status": "passed",
        "audit_kind": "real_artifact_step_zero_checkpoint_save_restore",
        "architecture_family": "onecore-v3",
        "architecture_version": "onecore-v3-corrected-spec-3",
        "config_sha256": evidence.V3Config().fingerprint,
        "manifest_sha256": evidence.EXPECTED_MANIFEST_SHA256,
        "conversion_report_sha256": evidence.EXPECTED_CONVERSION_REPORT_SHA256,
        "tokenizer_sha256": evidence.EXPECTED_TOKENIZER_SHA256,
        "tokenizer_artifact_sha256": evidence.EXPECTED_TOKENIZER_SHA256,
        "global_step": 0,
        "optimizer_updates": 0,
        "optimizer_state_entries": 0,
        "scheduler_type": "LambdaLR",
        "checkpoint_file_retained": True,
        "checkpoint_sha256": checkpoint_sha,
        "checkpoint_bytes": 12345,
        "initialization_kind": "donor_derived_calibrated_mlp",
        "initialization_seed": evidence.EXPECTED_INITIALIZATION_SEED,
        "training_request_sha256": evidence.EXPECTED_TRAINING_REQUEST_SHA256,
        "candidate_weights_sha256": candidate_sha,
        "quality_certified": False,
        "preliminary_graft_screen_passed": True,
        "validated_media_asset_hashes": evidence.EXPECTED_MEDIA_ASSET_HASHES,
        "accepted_external_records": evidence.EXPECTED_EXTERNAL_RECORDS,
        "media_assets_downloaded": 0,
        "loader_cursor_round_trip": True,
        "model_optimizer_scheduler_restored": True,
        "python_numpy_torch_rng_restored": True,
        "candidate_tensor_sha256": {
            str(index): {"gate": "1" * 64, "up": "2" * 64, "down": "3" * 64}
            for index in range(4)
        },
        "donor_lineage": deepcopy(evidence.EXPECTED_DONOR),
        "parent_lineage": {
            "run_id": str(metadata["run_id"]),
            "session": 1,
            "parent_checkpoint_sha256": None,
            "initialization": initialization,
        },
        "family_cursors": {
            family: {"rows_consumed": 0}
            for family in ("text", "tool", "image", "audio", "video")
        },
        "manifest_files": manifests,
        "source_cursor_count": 22,
    }


def test_initialization_evidence_accepts_a_dynamic_successful_run(monkeypatch):
    payload = _api_fixture()
    _install_api(monkeypatch, payload)
    metadata = evidence.verify_candidate_initialization_artifact(
        evidence.EXPECTED_REPOSITORY, RUN_ID, "read-token"
    )
    assert metadata["artifact_id"] == 201
    assert metadata["artifact_digest"].startswith("sha256:")
    assert metadata["run_id"] == RUN_ID
    assert metadata["resource_artifact_id"] == 203


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("workflow_id", 1),
        ("head_branch", "wrong-branch"),
        ("head_sha", "0" * 40),
        ("status", "in_progress"),
        ("conclusion", "failure"),
        ("event", "pull_request"),
    ],
)
def test_initialization_evidence_rejects_wrong_run_identity(monkeypatch, field, value):
    payload = _api_fixture()
    payload["run"][field] = value
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError):
        evidence.verify_candidate_initialization_artifact(
            evidence.EXPECTED_REPOSITORY, RUN_ID, "read-token"
        )


def test_initialization_evidence_rejects_missing_required_run_trigger(monkeypatch):
    payload = _api_fixture()
    payload["run"]["head_commit"]["message"] = "no markers"
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError, match="paired donor/resource trigger"):
        evidence.verify_candidate_initialization_artifact(
            evidence.EXPECTED_REPOSITORY, RUN_ID, "read-token"
        )


def test_initialization_evidence_rejects_failed_prerequisite_job(monkeypatch):
    payload = _api_fixture()
    payload["jobs"][3]["conclusion"] = "failure"
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError, match="required donor initialization job"):
        evidence.verify_candidate_initialization_artifact(
            evidence.EXPECTED_REPOSITORY, RUN_ID, "read-token"
        )


def test_initialization_evidence_rejects_expired_or_bad_artifacts(monkeypatch):
    for field, value in (("digest", "sha256:" + "0" * 64), ("expired", True)):
        payload = _api_fixture()
        payload["artifacts"][0][field] = value
        _install_api(monkeypatch, payload)
        with pytest.raises(ValueError):
            evidence.verify_candidate_initialization_artifact(
                evidence.EXPECTED_REPOSITORY, RUN_ID, "read-token"
            )


def test_initialization_report_verifies_dynamic_artifact_checkpoint_seed_and_lineage(monkeypatch):
    payload = _api_fixture()
    _install_api(monkeypatch, payload)
    metadata = evidence.verify_candidate_initialization_artifact(
        evidence.EXPECTED_REPOSITORY, RUN_ID, "read-token"
    )
    evidence.verify_candidate_initialization_report(_report(metadata), metadata)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("checkpoint_sha256", "0" * 63),
        ("candidate_weights_sha256", "0" * 64),
        ("initialization_seed", 4096),
        ("global_step", 1),
        ("optimizer_updates", 1),
        ("config_sha256", "0" * 64),
    ],
)
def test_initialization_report_rejects_modified_checkpoint_candidate_or_seed(monkeypatch, field, value):
    payload = _api_fixture()
    _install_api(monkeypatch, payload)
    metadata = evidence.verify_candidate_initialization_artifact(
        evidence.EXPECTED_REPOSITORY, RUN_ID, "read-token"
    )
    report = _report(metadata)
    report[field] = value
    with pytest.raises(ValueError):
        evidence.verify_candidate_initialization_report(report, metadata)


def test_initialization_report_rejects_any_advanced_family_cursor(monkeypatch):
    payload = _api_fixture()
    _install_api(monkeypatch, payload)
    metadata = evidence.verify_candidate_initialization_artifact(
        evidence.EXPECTED_REPOSITORY, RUN_ID, "read-token"
    )
    report = _report(metadata)
    report["family_cursors"]["audio"]["rows_consumed"] = 1
    with pytest.raises(ValueError, match="cursor advanced"):
        evidence.verify_candidate_initialization_report(report, metadata)


def test_initialization_report_rejects_parent_lineage_from_another_run(monkeypatch):
    payload = _api_fixture()
    _install_api(monkeypatch, payload)
    metadata = evidence.verify_candidate_initialization_artifact(
        evidence.EXPECTED_REPOSITORY, RUN_ID, "read-token"
    )
    report = _report(metadata)
    report["parent_lineage"]["run_id"] = "1"
    with pytest.raises(ValueError, match="exact initial step-zero lineage"):
        evidence.verify_candidate_initialization_report(report, metadata)
