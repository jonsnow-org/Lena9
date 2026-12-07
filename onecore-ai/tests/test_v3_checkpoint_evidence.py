from copy import deepcopy

import pytest

from onecore.v3 import checkpoint_evidence


def _fixture():
    head_sha = "a" * 40
    return {
        "run": {
            "id": 123456, "workflow_id": checkpoint_evidence.EXPECTED_WORKFLOW_ID,
            "path": checkpoint_evidence.EXPECTED_WORKFLOW_PATH, "event": "push",
            "head_branch": checkpoint_evidence.EXPECTED_BRANCH, "head_sha": head_sha,
            "head_commit": {"id": head_sha, "message": "fix(onecore): run [run-v3-checkpoint-audit]"},
            "status": "completed", "conclusion": "success",
        },
        "jobs": [
            {"id": 1, "name": checkpoint_evidence.EXPECTED_VERIFY_JOB, "status": "completed", "conclusion": "success"},
            {"id": 2, "name": checkpoint_evidence.EXPECTED_AUDIT_JOB, "status": "completed", "conclusion": "success"},
        ],
        "artifacts": [{
            "id": 987, "name": "onecore-v3-checkpoint-audit-123456",
            "size_in_bytes": 4096, "digest": "sha256:" + "b" * 64,
            "expired": False, "workflow_run": {"id": 123456},
        }],
    }


def _install_api(monkeypatch, payload):
    repo = checkpoint_evidence.EXPECTED_REPOSITORY
    base = f"{checkpoint_evidence.API_ROOT}/{repo}/actions/runs/123456"
    def fake_get(url, token):
        assert token == "read-token"
        if url == base: return deepcopy(payload["run"])
        if url == base + "/jobs?per_page=100": return {"jobs": deepcopy(payload["jobs"])}
        if url == base + "/artifacts?per_page=100": return {"artifacts": deepcopy(payload["artifacts"])}
        raise AssertionError(f"unexpected GitHub API URL: {url}")
    monkeypatch.setattr(checkpoint_evidence, "_get_json", fake_get)


def test_checkpoint_evidence_accepts_exact_successful_tagged_audit_run(monkeypatch):
    payload = _fixture()
    _install_api(monkeypatch, payload)
    result = checkpoint_evidence.verify_checkpoint_audit_artifact(
        checkpoint_evidence.EXPECTED_REPOSITORY, 123456, "read-token"
    )
    assert result["run_id"] == 123456
    assert result["head_sha"] == "a" * 40
    assert result["verify_job_id"] == 1
    assert result["audit_job_id"] == 2
    assert result["artifact_id"] == 987
    assert result["artifact_name"] == "onecore-v3-checkpoint-audit-123456"


@pytest.mark.parametrize(("field","value","message"), [
    ("workflow_id", 1, "workflow_id"), ("path", ".github/workflows/other.yml", "path"),
    ("head_branch", "wrong-branch", "head_branch"), ("status", "in_progress", "status"),
    ("conclusion", "failure", "conclusion"), ("event", "workflow_dispatch", "event"),
    ("head_sha", "bad", "commit SHA"),
])
def test_checkpoint_evidence_rejects_wrong_run_identity(monkeypatch, field, value, message):
    payload = _fixture()
    payload["run"][field] = value
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError, match=message):
        checkpoint_evidence.verify_checkpoint_audit_artifact(
            checkpoint_evidence.EXPECTED_REPOSITORY, 123456, "read-token"
        )


def test_checkpoint_evidence_rejects_missing_tag_or_mismatched_head_commit(monkeypatch):
    for field, value in (("message", "ordinary commit"), ("id", "f" * 40)):
        payload = _fixture()
        payload["run"]["head_commit"][field] = value
        _install_api(monkeypatch, payload)
        with pytest.raises(ValueError, match="explicit checkpoint-audit push tag"):
            checkpoint_evidence.verify_checkpoint_audit_artifact(
                checkpoint_evidence.EXPECTED_REPOSITORY, 123456, "read-token"
            )


@pytest.mark.parametrize("job_index", [0, 1])
def test_checkpoint_evidence_rejects_failed_required_jobs(monkeypatch, job_index):
    payload = _fixture()
    payload["jobs"][job_index]["conclusion"] = "failure"
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError, match="did not complete successfully"):
        checkpoint_evidence.verify_checkpoint_audit_artifact(
            checkpoint_evidence.EXPECTED_REPOSITORY, 123456, "read-token"
        )


@pytest.mark.parametrize("artifacts", [
    [],
    [{"id":987,"name":"onecore-v3-checkpoint-audit-123456","size_in_bytes":4096,
      "digest":"sha256:"+"b"*64,"expired":True,"workflow_run":{"id":123456}}],
    [{"id":987,"name":"onecore-v3-checkpoint-audit-123456","size_in_bytes":4096,
      "digest":"bad","expired":False,"workflow_run":{"id":123456}}],
    [{"id":987,"name":"onecore-v3-checkpoint-audit-123456","size_in_bytes":4096,
      "digest":"sha256:"+"b"*64,"expired":False,"workflow_run":{"id":999}}],
])
def test_checkpoint_evidence_rejects_missing_expired_or_unbound_artifacts(monkeypatch, artifacts):
    payload = _fixture()
    payload["artifacts"] = artifacts
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError):
        checkpoint_evidence.verify_checkpoint_audit_artifact(
            checkpoint_evidence.EXPECTED_REPOSITORY, 123456, "read-token"
        )


def _metadata():
    return {
        "format_version": 1, "repository": checkpoint_evidence.EXPECTED_REPOSITORY,
        "run_id": 123456, "workflow_id": checkpoint_evidence.EXPECTED_WORKFLOW_ID,
        "workflow_path": checkpoint_evidence.EXPECTED_WORKFLOW_PATH, "event": "push",
        "trigger_tag": checkpoint_evidence.EXPECTED_PUSH_TAG, "run_status": "completed",
        "run_conclusion": "success", "head_branch": checkpoint_evidence.EXPECTED_BRANCH,
        "head_sha": "a" * 40, "verify_job_id": 1, "audit_job_id": 2,
        "artifact_id": 987, "artifact_name": "onecore-v3-checkpoint-audit-123456",
        "artifact_size_bytes": 4096, "artifact_digest": "sha256:" + "b" * 64,
        "artifact_expired": False,
    }


def _report():
    return {
        "status": "passed", "audit_kind": "real_artifact_step_zero_checkpoint_save_restore",
        "repository": "jonsnow-org/Lena9", "architecture_family": "onecore-v3",
        "architecture_version": "onecore-v3-corrected-spec-3", "checkpoint_bytes": 1000,
        "checkpoint_file_retained": False, "checkpoint_sha256": "c" * 64,
        "config_sha256": checkpoint_evidence.V3Config().fingerprint,
        "conversion_report_sha256": checkpoint_evidence.EXPECTED_CONVERSION_REPORT_SHA256,
        "corpus_artifact_id": checkpoint_evidence.EXPECTED_CORPUS_ARTIFACT_ID,
        "accepted_external_records": checkpoint_evidence.EXPECTED_EXTERNAL_RECORDS,
        "family_cursors": {family: {"last_record_id": None, "last_source_cursor_id": None, "rows_consumed": 0}
            for family in ("text", "tool", "image", "audio", "video")},
        "global_step": 0, "limitations": [], "loader_cursor_round_trip": True,
        "manifest_files": {split: {"bytes": 1000, "records": count,
            "sha256": checkpoint_evidence.EXPECTED_SPLIT_SHA256[split]}
            for split, count in checkpoint_evidence.EXPECTED_COVERAGE.items()},
        "manifest_sha256": checkpoint_evidence.EXPECTED_MANIFEST_BUNDLE_SHA256,
        "media_assets_downloaded": 0,
        "model_optimizer_scheduler_restored": True, "optimizer_state_entries": 0,
        "optimizer_updates": 0, "parent_lineage": {"parent_checkpoint_sha256": None, "run_id": "123456", "session": 1},
        "python_numpy_torch_rng_restored": True, "quality_certified": False, "scheduler_type": "LambdaLR",
        "source_cursor_count": 22, "tokenizer_artifact_sha256": checkpoint_evidence.EXPECTED_TOKENIZER_SHA256,
        "tokenizer_evidence": {"vocab_size": 32000, "external_train_text_records": 591525,
            "validation_or_test_rows_used": 0, "v2_tokenizer_imported": False},
        "tokenizer_sha256": checkpoint_evidence.EXPECTED_TOKENIZER_SHA256,
        "validated_media_asset_hashes": checkpoint_evidence.EXPECTED_ASSET_HASHES,
    }


def test_checkpoint_audit_report_accepts_real_corrected_spec_three_step_zero_evidence():
    checkpoint_evidence.verify_checkpoint_audit_report(_report(), _metadata())


@pytest.mark.parametrize(("field","value","message"), [
    ("status", "failed", "status"), ("audit_kind", "metrics_only", "audit_kind"),
    ("architecture_version", "onecore-v2", "architecture_version"), ("global_step", 1, "global_step"),
    ("optimizer_updates", 1, "optimizer_updates"), ("scheduler_type", "StepLR", "scheduler_type"),
    ("checkpoint_file_retained", True, "checkpoint_file_retained"), ("quality_certified", True, "quality_certified"),
    ("config_sha256", "0" * 64, "config fingerprint"), ("tokenizer_sha256", "0" * 64, "tokenizer_sha256"),
    ("validated_media_asset_hashes", 0, "validated_media_asset_hashes"),
])
def test_checkpoint_audit_report_rejects_wrong_step_zero_evidence(field, value, message):
    report = _report()
    report[field] = value
    with pytest.raises(ValueError, match=message):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())


@pytest.mark.parametrize(("field","value","message"), [
    ("manifest_sha256", "0" * 64, "manifest bundle SHA-256"),
    ("conversion_report_sha256", "0" * 64, "conversion report SHA-256"),
])
def test_checkpoint_audit_report_rejects_unpinned_corpus_hashes(field, value, message):
    report = _report()
    report[field] = value
    with pytest.raises(ValueError, match=message):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())


@pytest.mark.parametrize(("field", "value"), [
    ("global_step", False),
    ("optimizer_updates", False),
    ("optimizer_state_entries", False),
    ("media_assets_downloaded", False),
    ("global_step", 0.0),
    ("optimizer_updates", 0.0),
    ("optimizer_state_entries", 0.0),
    ("media_assets_downloaded", 0.0),
])
def test_checkpoint_audit_report_rejects_bool_or_float_for_zero_counters(field, value):
    report = _report()
    report[field] = value
    with pytest.raises(ValueError, match=field):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())


@pytest.mark.parametrize(("field", "value"), [
    ("checkpoint_file_retained", 0),
    ("quality_certified", 0),
    ("loader_cursor_round_trip", 1),
    ("model_optimizer_scheduler_restored", 1),
    ("python_numpy_torch_rng_restored", 1),
])
def test_checkpoint_audit_report_rejects_integer_substitutes_for_boolean_evidence(field, value):
    report = _report()
    report[field] = value
    with pytest.raises(ValueError, match=field):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())


def test_checkpoint_audit_report_rejects_integer_substitute_in_nested_tokenizer_evidence():
    report = _report()
    report["tokenizer_evidence"]["v2_tokenizer_imported"] = 0
    with pytest.raises(ValueError, match="tokenizer provenance"):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())


@pytest.mark.parametrize("value", [False, 0.0])
def test_checkpoint_audit_report_rejects_non_integer_family_cursor_counts(value):
    report = _report()
    report["family_cursors"]["video"]["rows_consumed"] = value
    with pytest.raises(ValueError, match="family cursor advanced"):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())


@pytest.mark.parametrize("value", [False, 0.0])
def test_checkpoint_audit_report_rejects_non_integer_source_cursor_count(value):
    report = _report()
    report["source_cursor_count"] = value
    with pytest.raises(ValueError, match="source cursor count"):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())


@pytest.mark.parametrize("value", [False, 607625.0])
def test_checkpoint_audit_report_rejects_non_integer_manifest_record_count(value):
    report = _report()
    report["manifest_files"]["train"]["records"] = value
    with pytest.raises(ValueError, match="train manifest coverage"):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())


def test_checkpoint_audit_report_rejects_integer_substitute_for_artifact_expiry_boolean():
    metadata = _metadata()
    metadata["artifact_expired"] = 0
    with pytest.raises(ValueError, match="artifact_expired"):
        checkpoint_evidence.verify_checkpoint_audit_report(_report(), metadata)


def test_checkpoint_audit_report_rejects_boolean_substitute_for_metadata_version():
    metadata = _metadata()
    metadata["format_version"] = True
    with pytest.raises(ValueError, match="format_version"):
        checkpoint_evidence.verify_checkpoint_audit_report(_report(), metadata)


def test_checkpoint_audit_report_rejects_unpinned_split_manifest_hash():
    report = _report()
    report["manifest_files"]["validation"]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="validation manifest SHA-256"):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())


def test_checkpoint_audit_report_rejects_missing_or_advanced_family_cursors():
    report = _report()
    del report["family_cursors"]["video"]
    with pytest.raises(ValueError, match="five initial family cursors"):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())
    report = _report()
    report["family_cursors"]["audio"]["rows_consumed"] = 1
    with pytest.raises(ValueError, match="cursor advanced"):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())


@pytest.mark.parametrize(("field", "value"), [
    ("run_id", 123456),
    ("session", True),
    ("session", 1.0),
])
def test_checkpoint_audit_report_rejects_lineage_type_coercion(field, value):
    report = _report()
    report["parent_lineage"][field] = value
    with pytest.raises(ValueError, match="parent lineage"):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())


def test_checkpoint_audit_report_rejects_changed_split_coverage_and_lineage():
    report = _report()
    report["manifest_files"]["train"]["records"] -= 1
    with pytest.raises(ValueError, match="train manifest coverage"):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())
    report = _report()
    report["parent_lineage"]["run_id"] = "999"
    with pytest.raises(ValueError, match="parent lineage"):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())


def test_training_gate_alignment_accepts_exact_same_v3_config_and_corpus():
    checkpoint = _report()
    resource = {
        "config_sha256": checkpoint["config_sha256"],
        "manifest_bundle_sha256": checkpoint["manifest_sha256"],
        "conversion_report_sha256": checkpoint["conversion_report_sha256"],
        "train_manifest_sha256": checkpoint["manifest_files"]["train"]["sha256"],
        "model_report": {"architecture_version": checkpoint["architecture_version"]},
        "data_loader_benchmark": {
            "tokenizer_sha256": checkpoint["tokenizer_sha256"],
            "optimizer_updates": 0,
        },
        "optimizer_updates": 0,
    }
    checkpoint_evidence.verify_training_gate_alignment(resource, checkpoint)


@pytest.mark.parametrize("field", [
    "config_sha256", "manifest_bundle_sha256", "conversion_report_sha256",
    "train_manifest_sha256",
])
def test_training_gate_alignment_rejects_mismatched_provenance(field):
    checkpoint = _report()
    resource = {
        "config_sha256": checkpoint["config_sha256"],
        "manifest_bundle_sha256": checkpoint["manifest_sha256"],
        "conversion_report_sha256": checkpoint["conversion_report_sha256"],
        "train_manifest_sha256": checkpoint["manifest_files"]["train"]["sha256"],
        "model_report": {"architecture_version": checkpoint["architecture_version"]},
        "data_loader_benchmark": {
            "tokenizer_sha256": checkpoint["tokenizer_sha256"],
            "optimizer_updates": 0,
        },
        "optimizer_updates": 0,
    }
    resource[field] = "0" * 64
    with pytest.raises(ValueError, match="disagree"):
        checkpoint_evidence.verify_training_gate_alignment(resource, checkpoint)


def test_training_gate_alignment_rejects_tokenizer_architecture_or_optimizer_mismatch():
    checkpoint = _report()
    resource = {
        "config_sha256": checkpoint["config_sha256"],
        "manifest_bundle_sha256": checkpoint["manifest_sha256"],
        "conversion_report_sha256": checkpoint["conversion_report_sha256"],
        "train_manifest_sha256": checkpoint["manifest_files"]["train"]["sha256"],
        "model_report": {"architecture_version": checkpoint["architecture_version"]},
        "data_loader_benchmark": {
            "tokenizer_sha256": checkpoint["tokenizer_sha256"],
            "optimizer_updates": 0,
        },
        "optimizer_updates": 0,
    }
    resource["data_loader_benchmark"]["tokenizer_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="tokenizer SHA"):
        checkpoint_evidence.verify_training_gate_alignment(resource, checkpoint)
    resource["data_loader_benchmark"]["tokenizer_sha256"] = checkpoint["tokenizer_sha256"]
    resource["model_report"]["architecture_version"] = "onecore-v2"
    with pytest.raises(ValueError, match="architecture version"):
        checkpoint_evidence.verify_training_gate_alignment(resource, checkpoint)
    resource["model_report"]["architecture_version"] = checkpoint["architecture_version"]
    resource["optimizer_updates"] = 1
    with pytest.raises(ValueError, match="zero-optimizer"):
        checkpoint_evidence.verify_training_gate_alignment(resource, checkpoint)
    resource["optimizer_updates"] = False
    with pytest.raises(ValueError, match="zero-optimizer"):
        checkpoint_evidence.verify_training_gate_alignment(resource, checkpoint)
    resource["optimizer_updates"] = 0
    resource["data_loader_benchmark"]["optimizer_updates"] = False
    with pytest.raises(ValueError, match="zero-optimizer"):
        checkpoint_evidence.verify_training_gate_alignment(resource, checkpoint)


def test_checkpoint_audit_report_rejects_wrong_repository_or_run_metadata():
    metadata = _metadata()
    metadata["repository"] = "other/repo"
    with pytest.raises(ValueError, match="repository"):
        checkpoint_evidence.verify_checkpoint_audit_report(_report(), metadata)
    report = _report()
    report["repository"] = "other/repo"
    with pytest.raises(ValueError, match="repository"):
        checkpoint_evidence.verify_checkpoint_audit_report(report, _metadata())
