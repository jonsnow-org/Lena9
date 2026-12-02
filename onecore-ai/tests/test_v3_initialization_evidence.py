from copy import deepcopy

import pytest

from onecore.v3 import initialization_evidence as evidence


def _api_fixture():
    return {
        "run": {
            "id": evidence.EXPECTED_RUN_ID,
            "workflow_id": evidence.EXPECTED_WORKFLOW_ID,
            "path": evidence.EXPECTED_WORKFLOW_PATH,
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "head_branch": evidence.EXPECTED_BRANCH,
            "head_sha": evidence.EXPECTED_HEAD_SHA,
            "head_commit": {
                "id": evidence.EXPECTED_HEAD_SHA,
                "message": "fix(onecore-v3): seeded initialization [run-v3-candidate-checkpoint-audit:46760558735]",
            },
        },
        "jobs": [
            {
                "id": evidence.EXPECTED_VERIFY_JOB_ID,
                "name": evidence.EXPECTED_VERIFY_JOB,
                "status": "completed",
                "conclusion": "success",
            },
            {
                "id": evidence.EXPECTED_INITIALIZATION_JOB_ID,
                "name": evidence.EXPECTED_INITIALIZATION_JOB,
                "status": "completed",
                "conclusion": "success",
            },
        ],
        "artifacts": [{
            "id": evidence.EXPECTED_ARTIFACT_ID,
            "name": evidence.EXPECTED_ARTIFACT_NAME,
            "size_in_bytes": evidence.EXPECTED_ARTIFACT_SIZE,
            "digest": evidence.EXPECTED_ARTIFACT_DIGEST,
            "expired": False,
            "workflow_run": {"id": evidence.EXPECTED_RUN_ID},
        }],
    }


def _install_api(monkeypatch, payload):
    base = (
        f"{evidence.API_ROOT}/{evidence.EXPECTED_REPOSITORY}/actions/runs/"
        f"{evidence.EXPECTED_RUN_ID}"
    )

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
    initialization = {
        "kind": "donor_derived_calibrated_mlp",
        "candidate_sha256": evidence.EXPECTED_CANDIDATE_SHA256,
        "approved_for_training": False,
        "whole_model_quality_certified": False,
        "donor": deepcopy(evidence.EXPECTED_DONOR),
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
        "config_sha256": evidence.EXPECTED_CONFIG_SHA256,
        "manifest_sha256": evidence.EXPECTED_MANIFEST_SHA256,
        "conversion_report_sha256": evidence.EXPECTED_CONVERSION_REPORT_SHA256,
        "tokenizer_sha256": evidence.EXPECTED_TOKENIZER_SHA256,
        "tokenizer_artifact_sha256": evidence.EXPECTED_TOKENIZER_SHA256,
        "global_step": 0,
        "optimizer_updates": 0,
        "optimizer_state_entries": 0,
        "scheduler_type": "LambdaLR",
        "checkpoint_file_retained": True,
        "checkpoint_sha256": evidence.EXPECTED_CHECKPOINT_SHA256,
        "checkpoint_bytes": evidence.EXPECTED_CHECKPOINT_BYTES,
        "initialization_kind": "donor_derived_calibrated_mlp",
        "initialization_seed": 20261124,
        "training_request_sha256": evidence.EXPECTED_TRAINING_REQUEST_SHA256,
        "candidate_weights_sha256": evidence.EXPECTED_CANDIDATE_SHA256,
        "quality_certified": False,
        "preliminary_graft_screen_passed": True,
        "validated_media_asset_hashes": 20607,
        "accepted_external_records": 654088,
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
            "run_id": str(evidence.EXPECTED_RUN_ID),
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


def test_candidate_initialization_evidence_accepts_only_the_pinned_successful_run(monkeypatch):
    payload = _api_fixture()
    _install_api(monkeypatch, payload)
    metadata = evidence.verify_candidate_initialization_artifact(
        evidence.EXPECTED_REPOSITORY, evidence.EXPECTED_RUN_ID, "read-token"
    )
    assert metadata["artifact_id"] == evidence.EXPECTED_ARTIFACT_ID
    assert metadata["artifact_digest"] == evidence.EXPECTED_ARTIFACT_DIGEST
    assert metadata["checkpoint_sha256"] == evidence.EXPECTED_CHECKPOINT_SHA256


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("workflow_id", 1),
        ("head_branch", "main"),
        ("head_sha", "0" * 40),
        ("status", "in_progress"),
        ("conclusion", "failure"),
    ],
)
def test_candidate_initialization_evidence_rejects_wrong_run_identity(monkeypatch, field, value):
    payload = _api_fixture()
    payload["run"][field] = value
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError):
        evidence.verify_candidate_initialization_artifact(
            evidence.EXPECTED_REPOSITORY, evidence.EXPECTED_RUN_ID, "read-token"
        )


def test_candidate_initialization_evidence_rejects_a_failed_initialization_job(monkeypatch):
    payload = _api_fixture()
    payload["jobs"][1]["conclusion"] = "failure"
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError, match="required candidate initialization job"):
        evidence.verify_candidate_initialization_artifact(
            evidence.EXPECTED_REPOSITORY, evidence.EXPECTED_RUN_ID, "read-token"
        )


def test_candidate_initialization_evidence_rejects_changed_or_expired_artifact(monkeypatch):
    for field, value in (("digest", "sha256:" + "0" * 64), ("expired", True)):
        payload = _api_fixture()
        payload["artifacts"][0][field] = value
        _install_api(monkeypatch, payload)
        with pytest.raises(ValueError, match="artifact metadata changed"):
            evidence.verify_candidate_initialization_artifact(
                evidence.EXPECTED_REPOSITORY, evidence.EXPECTED_RUN_ID, "read-token"
            )


def test_candidate_initialization_report_verifies_step_zero_seed_corpus_and_donor_lineage(monkeypatch):
    payload = _api_fixture()
    _install_api(monkeypatch, payload)
    metadata = evidence.verify_candidate_initialization_artifact(
        evidence.EXPECTED_REPOSITORY, evidence.EXPECTED_RUN_ID, "read-token"
    )
    report = _report(metadata)
    evidence.verify_candidate_initialization_report(report, metadata)


def test_candidate_initialization_report_rejects_wrong_checkpoint_candidate_or_seed(monkeypatch):
    payload = _api_fixture()
    _install_api(monkeypatch, payload)
    metadata = evidence.verify_candidate_initialization_artifact(
        evidence.EXPECTED_REPOSITORY, evidence.EXPECTED_RUN_ID, "read-token"
    )
    for field, value in (
        ("checkpoint_sha256", "0" * 64),
        ("candidate_weights_sha256", "0" * 64),
        ("initialization_seed", 4096),
        ("global_step", 1),
        ("optimizer_updates", 1),
    ):
        report = _report(metadata)
        report[field] = value
        with pytest.raises(ValueError, match=field):
            evidence.verify_candidate_initialization_report(report, metadata)


def test_candidate_initialization_report_rejects_any_advanced_family_cursor(monkeypatch):
    payload = _api_fixture()
    _install_api(monkeypatch, payload)
    metadata = evidence.verify_candidate_initialization_artifact(
        evidence.EXPECTED_REPOSITORY, evidence.EXPECTED_RUN_ID, "read-token"
    )
    report = _report(metadata)
    report["family_cursors"]["audio"]["rows_consumed"] = 1
    with pytest.raises(ValueError, match="cursor advanced"):
        evidence.verify_candidate_initialization_report(report, metadata)
