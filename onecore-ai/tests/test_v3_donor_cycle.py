import pytest

from onecore.v3.donor_cycle import (
    paired_improvement_evidence,
    paired_non_regression_evidence,
)


def test_paired_improvement_requires_corrected_confidence_and_gain_floor():
    baseline = [4.0] * 24
    candidate = [3.8] * 24
    evidence = paired_improvement_evidence(
        baseline, candidate, comparisons=16, minimum_mean_gain=1e-4
    )
    assert evidence["passed"] is True
    assert evidence["bonferroni_adjusted_p_value"] <= 0.05
    assert evidence["one_sided_lower_confidence_bound"] > 1e-4


def test_paired_improvement_rejects_small_or_inconsistent_gains():
    baseline = [4.0] * 24
    candidate = [3.99999] * 24
    evidence = paired_improvement_evidence(
        baseline, candidate, comparisons=16, minimum_mean_gain=1e-4
    )
    assert evidence["passed"] is False


def test_paired_improvement_rejects_mixed_results_after_bonferroni_correction():
    baseline = [4.0] * 24
    candidate = [3.8] * 12 + [4.2] * 12
    evidence = paired_improvement_evidence(
        baseline, candidate, comparisons=16, minimum_mean_gain=1e-4
    )
    assert evidence["passed"] is False


def test_paired_non_regression_rejects_a_guard_group_with_clear_degradation():
    baseline = [4.0] * 12
    candidate = [4.2] * 12
    evidence = paired_non_regression_evidence(
        baseline, candidate, comparisons=3, maximum_mean_regression=0.0
    )
    assert evidence["passed"] is False
    assert evidence["one_sided_upper_confidence_bound"] > 0.0


def test_paired_non_regression_accepts_a_guard_group_with_clear_improvement():
    baseline = [4.0] * 12
    candidate = [3.8] * 12
    evidence = paired_non_regression_evidence(
        baseline, candidate, comparisons=3, maximum_mean_regression=0.0
    )
    assert evidence["passed"] is True


@pytest.mark.parametrize(
    ("baseline", "candidate"),
    [
        ([1.0, 2.0, 3.0], [1.0, 2.0]),
        ([1.0, 2.0, float("nan"), 4.0], [1.0, 2.0, 3.0, 4.0]),
    ],
)
def test_paired_evidence_rejects_mismatched_or_nonfinite_inputs(baseline, candidate):
    with pytest.raises(ValueError):
        paired_improvement_evidence(baseline, candidate)


def test_paired_evidence_rejects_boolean_comparison_count():
    with pytest.raises(ValueError, match="comparisons"):
        paired_improvement_evidence([4.0] * 4, [3.0] * 4, comparisons=True)
