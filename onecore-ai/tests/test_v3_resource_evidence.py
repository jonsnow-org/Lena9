from copy import deepcopy

import pytest

from onecore.v3 import resource_evidence


def _fixture(event="workflow_dispatch"):
    head_commit = {"id": "a" * 40, "message": "ci(onecore): run [run-v3-resource-benchmark]"}
    run = {
        "id": 123456,
        "workflow_id": resource_evidence.EXPECTED_WORKFLOW_ID,
        "path": resource_evidence.EXPECTED_WORKFLOW_PATH,
        "event": event,
        "head_branch": resource_evidence.EXPECTED_BRANCH,
        "head_sha": "a" * 40,
        "status": "completed",
        "conclusion": "success",
        **({"head_commit": head_commit} if event == "push" else {}),
    }
    jobs = [
        {"id": 1, "name": resource_evidence.VERIFY_JOB_NAME, "status": "completed", "conclusion": "success"},
        {"id": 2, "name": resource_evidence.BENCHMARK_JOB_NAME, "status": "completed", "conclusion": "success"},
    ]
    artifacts = [{
        "id": 987,
        "name": "onecore-v3-resource-benchmark-123456",
        "size_in_bytes": 4096,
        "digest": "sha256:" + "b" * 64,
        "expired": False,
        "workflow_run": {"id": 123456},
    }]
    return {"run": run, "jobs": jobs, "artifacts": artifacts}


def _install_api(monkeypatch, payload):
    repo = "jonsnow-org/Lena9"
    base = f"{resource_evidence.API_ROOT}/{repo}/actions/runs/123456"

    def fake_get(url, token):
        assert token == "read-token"
        if url == base:
            return deepcopy(payload["run"])
        if url == base + "/jobs?per_page=100":
            return {"jobs": deepcopy(payload["jobs"])}
        if url == base + "/artifacts?per_page=100":
            return {"artifacts": deepcopy(payload["artifacts"])}
        raise AssertionError(f"unexpected GitHub API URL: {url}")

    monkeypatch.setattr(resource_evidence, "_get_json", fake_get)


@pytest.mark.parametrize("event", ["workflow_dispatch", "push"])
def test_resource_evidence_accepts_successful_manual_or_explicitly_tagged_v3_benchmark(monkeypatch, event):
    payload = _fixture(event=event)
    _install_api(monkeypatch, payload)
    result = resource_evidence.verify_resource_benchmark_artifact(
        "jonsnow-org/Lena9", "123456", "read-token"
    )
    assert result["run_id"] == 123456
    assert result["head_sha"] == "a" * 40
    assert result["artifact_id"] == 987
    assert result["artifact_name"] == "onecore-v3-resource-benchmark-123456"
    assert result["artifact_digest"] == "sha256:" + "b" * 64
    assert result["verify_job_id"] == 1
    assert result["benchmark_job_id"] == 2
    assert result["event"] == event
    assert result["trigger_tag"] == (resource_evidence.RESOURCE_BENCHMARK_PUSH_TAG if event == "push" else None)


def test_resource_evidence_rejects_an_untagged_push(monkeypatch):
    payload = _fixture(event="push")
    payload["run"]["head_commit"]["message"] = "ordinary documentation update"
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError, match="explicit resource tag"):
        resource_evidence.verify_resource_benchmark_artifact(
            "jonsnow-org/Lena9", "123456", "read-token"
        )


def test_resource_evidence_rejects_a_push_with_a_different_head_commit(monkeypatch):
    payload = _fixture(event="push")
    payload["run"]["head_commit"]["id"] = "f" * 40
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError, match="exact head commit"):
        resource_evidence.verify_resource_benchmark_artifact(
            "jonsnow-org/Lena9", "123456", "read-token"
        )


def test_resource_evidence_rejects_an_unsupported_trigger_event(monkeypatch):
    payload = _fixture(event="schedule")
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError, match="unsupported event"):
        resource_evidence.verify_resource_benchmark_artifact(
            "jonsnow-org/Lena9", "123456", "read-token"
        )


def test_resource_evidence_accepts_only_a_successful_manual_v3_benchmark_legacy_body(monkeypatch):
    payload = _fixture()
    _install_api(monkeypatch, payload)
    result = resource_evidence.verify_resource_benchmark_artifact(
        "jonsnow-org/Lena9", "123456", "read-token"
    )
    assert result["run_id"] == 123456
    assert result["head_sha"] == "a" * 40
    assert result["artifact_id"] == 987
    assert result["artifact_name"] == "onecore-v3-resource-benchmark-123456"
    assert result["artifact_digest"] == "sha256:" + "b" * 64
    assert result["verify_job_id"] == 1
    assert result["benchmark_job_id"] == 2


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("workflow_id", 999, "workflow_id"),
        ("path", ".github/workflows/other.yml", "path"),
        ("event", "schedule", "unsupported event"),
        ("head_branch", "wrong-branch", "head_branch"),
        ("status", "in_progress", "status"),
        ("conclusion", "failure", "conclusion"),
        ("head_sha", "not-a-commit", "commit SHA"),
    ],
)
def test_resource_evidence_rejects_wrong_run_identity(monkeypatch, field, value, message):
    payload = _fixture()
    payload["run"][field] = value
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError, match=message):
        resource_evidence.verify_resource_benchmark_artifact(
            "jonsnow-org/Lena9", "123456", "read-token"
        )


@pytest.mark.parametrize(
    ("job_index", "status", "conclusion"),
    [(0, "completed", "failure"), (1, "completed", "skipped"), (1, "in_progress", None)],
)
def test_resource_evidence_rejects_failed_or_skipped_jobs(monkeypatch, job_index, status, conclusion):
    payload = _fixture()
    payload["jobs"][job_index]["status"] = status
    payload["jobs"][job_index]["conclusion"] = conclusion
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError, match="did not complete successfully"):
        resource_evidence.verify_resource_benchmark_artifact(
            "jonsnow-org/Lena9", "123456", "read-token"
        )


@pytest.mark.parametrize("artifacts", [[], [
    {
        "id": 987, "name": "onecore-v3-resource-benchmark-123456",
        "size_in_bytes": 4096, "digest": "sha256:" + "b" * 64,
        "expired": True, "workflow_run": {"id": 123456},
    },
], [
    {
        "id": 987, "name": "onecore-v3-resource-benchmark-123456",
        "size_in_bytes": 4096, "digest": "not-a-digest",
        "expired": False, "workflow_run": {"id": 123456},
    },
], [
    {
        "id": 987, "name": "onecore-v3-resource-benchmark-123456",
        "size_in_bytes": 4096, "digest": "sha256:" + "b" * 64,
        "expired": False, "workflow_run": {"id": 999},
    },
]])
def test_resource_evidence_rejects_missing_expired_or_unbound_artifacts(monkeypatch, artifacts):
    payload = _fixture()
    payload["artifacts"] = artifacts
    _install_api(monkeypatch, payload)
    with pytest.raises(ValueError):
        resource_evidence.verify_resource_benchmark_artifact(
            "jonsnow-org/Lena9", "123456", "read-token"
        )


def test_resource_evidence_rejects_invalid_repository_run_id_and_token():
    with pytest.raises(ValueError, match="owner/name"):
        resource_evidence.verify_resource_benchmark_artifact("../Lena9", "123456", "read-token")
    with pytest.raises(ValueError, match="positive integer"):
        resource_evidence.verify_resource_benchmark_artifact("jonsnow-org/Lena9", "12x", "read-token")
    with pytest.raises(ValueError, match="token"):
        resource_evidence.verify_resource_benchmark_artifact("jonsnow-org/Lena9", "123456", "")



def _report_identity():
    return {
        "github_run_id": "123456",
        "github_repository": "jonsnow-org/Lena9",
        "github_ref": "refs/heads/research/onecore-v3-implementation",
        "github_sha": "a" * 40,
    }


def _verified_metadata():
    return {
        "format_version": 1,
        "repository": "jonsnow-org/Lena9",
        "run_id": 123456,
        "workflow_id": resource_evidence.EXPECTED_WORKFLOW_ID,
        "workflow_path": resource_evidence.EXPECTED_WORKFLOW_PATH,
        "event": "workflow_dispatch",
        "trigger_tag": None,
        "run_status": "completed",
        "run_conclusion": "success",
        "head_branch": resource_evidence.EXPECTED_BRANCH,
        "head_sha": "a" * 40,
        "verify_job_id": 1,
        "benchmark_job_id": 2,
        "artifact_id": 987,
        "artifact_name": "onecore-v3-resource-benchmark-123456",
        "artifact_size_bytes": 4096,
        "artifact_digest": "sha256:" + "b" * 64,
        "artifact_expired": False,
    }


@pytest.mark.parametrize(
    ("event", "trigger_tag"),
    [
        ("workflow_dispatch", None),
        ("push", resource_evidence.RESOURCE_BENCHMARK_PUSH_TAG),
    ],
)
def test_resource_evidence_binds_report_to_exact_verified_run_and_artifact(event, trigger_tag):
    metadata = _verified_metadata()
    metadata["event"] = event
    metadata["trigger_tag"] = trigger_tag
    resource_evidence.verify_resource_benchmark_report_binding(
        _report_identity(), metadata
    )


def test_resource_evidence_rejects_push_metadata_without_the_required_tag():
    metadata = _verified_metadata()
    metadata["event"] = "push"
    metadata["trigger_tag"] = None
    with pytest.raises(ValueError, match="explicit push trigger tag"):
        resource_evidence.verify_resource_benchmark_report_binding(
            _report_identity(), metadata
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("github_run_id", "999999", "run id"),
        ("github_repository", "other/repository", "repository"),
        ("github_ref", "refs/heads/wrong-branch", "ref"),
        ("github_sha", "f" * 40, "commit SHA"),
    ],
)
def test_resource_evidence_rejects_report_identity_mismatch(field, value, message):
    report = _report_identity()
    report[field] = value
    with pytest.raises(ValueError, match=message):
        resource_evidence.verify_resource_benchmark_report_binding(
            report, _verified_metadata()
        )



def _measured_report_fixture():
    families = ("text", "tool", "image", "audio", "video")
    return {
        "format_version": 1,
        "status": "measured",
        "benchmark_kind": "cpu_v3_joint_loader_plus_per_family_diagnostics_and_joint_objective_without_optimizer_step",
        "optimizer_updates": 0,
        "optimizer_state_allocated": True,
        "cpu": {"cuda_available": False, "threads": 4},
        "config_sha256": "c" * 64,
        "model_report": {
            "architecture_version": "onecore-v3-corrected-spec-3",
            "trainable_parameters": 86_152_897,
            "config_sha256": "c" * 64,
            "quality_certified": False,
            "promotion_status": "blocked_pending_measured_heldout_evaluation_and_approved_thresholds",
        },
        "manifest_gate": {"passed": True},
        "manifest_bundle_sha256": "a" * 64,
        "train_manifest_sha256": "b" * 64,
        "benchmarks": [
            {
                "family": family,
                "status": "success",
                "optimizer_step_executed": False,
                "iterations": 5,
                "measured_iterations": 5,
                "peak_rss_bytes": 1000,
                "process_tree_peak_rss_bytes_observed": 1200,
                "inference_units_per_second": 1.5,
                "forward_backward_units_per_second": 0.75,
            }
            for family in families
        ],
        "data_loader_benchmark": {
            "status": "success",
            "optimizer_updates": 0,
            "checkpoint_writes": 0,
            "checkpointable": False,
            "cuda_available": False,
            "measured_joint_steps": 20,
            "five_family_micro_batches_per_second": 10.0,
        },
        "joint_training_memory": {
            "status": "success",
            "optimizer_updates": 0,
            "optimizer_step_executed": False,
            "optimizer_state_allocated": True,
            "optimizer_state_bytes": 1000,
            "parameter_count": 86_152_897,
            "family_results": {family: {} for family in families},
        },
        "memory_accounting": {
            "parent_process_peak_rss_bytes": 1000,
            "max_worker_process_peak_rss_bytes": 2000,
            "observed_process_tree_peak_rss_bytes": 2500,
            "conservative_process_tree_rss_upper_bound_bytes": 3000,
        },
    }


def test_resource_report_integrity_accepts_only_successful_five_family_zero_update_measurements():
    report = _measured_report_fixture()
    resource_evidence.verify_resource_benchmark_report_integrity(report)


@pytest.mark.parametrize(
    "mutation,message",
    [
        (lambda r: r.update(status="failed"), "not a completed measured report"),
        (lambda r: r.update(optimizer_updates=1), "zero optimizer updates"),
        (lambda r: r["benchmarks"].pop(), "too few per-family"),
        (lambda r: r["benchmarks"][0].update(status="failed"), "case 0 did not succeed"),
        (lambda r: r["benchmarks"][0].update(optimizer_step_executed=True), "executed an optimizer step"),
        (lambda r: r["data_loader_benchmark"].update(status="failed"), "data-loader measurement did not pass"),
        (lambda r: r["joint_training_memory"].update(optimizer_step_executed=True), "joint five-family"),
        (lambda r: r["model_report"].update(trainable_parameters=57_579_201), "does not match"),
        (lambda r: r["cpu"].update(cuda_available=True), "CPU-only runtime"),
        (lambda r: r["memory_accounting"].update(conservative_process_tree_rss_upper_bound_bytes=1), "below the measured observed peak"),
    ],
)
def test_resource_report_integrity_rejects_partial_or_unsafe_measurements(mutation, message):
    report = _measured_report_fixture()
    mutation(report)
    with pytest.raises(ValueError, match=message):
        resource_evidence.verify_resource_benchmark_report_integrity(report)

