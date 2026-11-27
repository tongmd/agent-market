from itertools import product

import numpy as np
import pytest
from scipy.stats import beta as beta_distribution

from agent_market.evidence import (
    completion_intervals,
    estimate_evidence,
    pattern_mixture_bounds,
    validate_reference_error,
    validate_evidence_record,
)


GROUP = dict(
    agent_id="agent",
    policy_id="policy",
    family="repair",
    difficulty="standard",
    configuration="model-v1",
    price_band=[25, 35],
)


def record(identifier="task", **changes):
    result = {
        **{k: v for k, v in GROUP.items() if k != "price_band"},
        "task_id": identifier,
        "price": 30,
        "source": "production",
        "delivered": True,
        "accepted": True,
        "correct": True,
        "audit_sampled": True,
    }
    result.update(changes)
    return result


def cells_records(cells, *, prefix="a", **changes):
    return [
        record(f"{prefix}-{y}-{a}-{i}", accepted=bool(a), correct=bool(y), **changes)
        for y, a in product(range(2), repeat=2)
        for i in range(cells[y][a])
    ]


def test_cold_start_is_explicitly_unsupported_and_unrestricted():
    result = estimate_evidence([], **GROUP)
    assert result["supported"] is False
    assert result["price_supported"] is False
    assert all(interval == [0, 1] for interval in result["intervals"].values())


def test_independent_audit_counts_and_delivery_denominators():
    rows = cells_records([[3, 2], [1, 4]])
    rows += [record("no-delivery", delivered=False, accepted=None, correct=None, audit_sampled=False)]
    rows += [record("unaudited", accepted=True, correct=True, audit_sampled=False)]
    result = estimate_evidence(rows, **GROUP)
    assert result["counts"]["cells"] == [[3, 2], [1, 4]]
    assert result["counts"]["attempts"] == 12
    assert result["counts"]["resolved_audits"] == 10
    assert result["mean"]["pi"] == pytest.approx(2 / 14)
    assert result["mean"]["q"] == pytest.approx(6 / 12)
    assert result["mean"]["alpha"] == pytest.approx(3 / 7)
    assert result["mean"]["beta"] == pytest.approx(2 / 7)
    assert result["moments"]["accepted_correct"] == pytest.approx((12 / 14) * 0.5 * (5 / 7))


def test_acceptance_alone_never_creates_quality_evidence():
    rows = [record(str(i), audit_sampled=False, correct=None) for i in range(100)]
    result = estimate_evidence(rows, **GROUP)
    assert result["supported"] is False
    assert result["price_supported"] is True
    assert result["mean"]["q"] == 0.5
    assert result["counts"]["sampled_audits"] == 0
    assert result["counts"]["unresolved_accepted"] == 0


@pytest.mark.parametrize(
    "change",
    [
        {"policy_id": "other"},
        {"configuration": "model-v2"},
        {"family": "marketing"},
        {"difficulty": "hard"},
        {"price": 24},
        {"price": 36},
        {"source": "fixed_fee_qualification"},
        {"source": "qualification"},
        {"authorized": False},
    ],
)
def test_exact_group_and_production_price_support(change):
    result = estimate_evidence([record(**change)], **GROUP)
    assert result["supported"] is False
    assert result["counts"]["attempts"] == 0


def test_contingent_pilot_qualifies_but_duplicate_task_never_counts_twice():
    row = record(source="contingent_price_pilot")
    result = estimate_evidence([row, dict(row)], **GROUP)
    assert result["supported"] is True
    assert result["counts"]["attempts"] == 1
    assert result["counts"]["duplicates_removed"] == 1
    with pytest.raises(ValueError, match="conflicting"):
        estimate_evidence([row, {**row, "correct": False}], **GROUP)


def test_pending_policy_decision_is_not_misclassified_as_rejection():
    result = estimate_evidence([record(accepted=None)], **GROUP)
    assert result["counts"]["pending_audits"] == 1
    assert result["counts"]["sampled_audits"] == 0
    assert result["supported"] is False


@pytest.mark.parametrize("audit_sampled", [True, False])
def test_one_failed_verification_blocks_production_despite_200_previous_good_outcomes(audit_sampled):
    from agent_market.economics import score_offer

    rows = cells_records([[0, 0], [0, 200]])
    rows.append(record("verifier-outage", accepted=None, correct=None, audit_sampled=audit_sampled))
    result = estimate_evidence(rows, **GROUP)
    assert result["supported"] is False
    assert result["support_reason"] == "unresolved_verification_completion"
    assert result["verification_failure_count"] == 1
    assert result["counts"]["resolved_audits"] == 200
    assert result["mean"]["q"] > 0.99
    assert all(result["intervals"][k] == [0.0, 1.0] for k in ("q", "alpha", "beta"))
    score = score_offer(result, price=30, value=1000, loss=0, fee=0, tolerance=10000, outside=-1000)
    assert not score["eligible"] and "unsupported_evidence" in score["reasons"]


def test_nondelivery_with_null_acceptance_does_not_trigger_verification_failure_gate():
    rows = cells_records([[0, 0], [0, 200]])
    rows.append(record("no-artifact", delivered=False, accepted=None, correct=None, audit_sampled=False))
    result = estimate_evidence(rows, **GROUP)
    assert result["supported"] is True
    assert result["verification_failure_count"] == 0
    assert result["support_reason"] is None


def test_replacement_policy_does_not_inherit_failed_verification_gate():
    rows = cells_records([[0, 0], [0, 200]])
    rows.append(record("old-outage", accepted=None, correct=None))
    rows += cells_records([[0, 0], [0, 10]], prefix="new", policy_id="replacement")
    result = estimate_evidence(rows, **{**GROUP, "policy_id": "replacement"})
    assert result["supported"]
    assert result["verification_failure_count"] == 0


def test_completion_endpoints_equal_exhaustive_allocation_enumeration():
    rng = np.random.default_rng(7)
    for _ in range(30):
        cells = rng.integers(0, 15, (2, 2))
        missing = list(map(int, rng.integers(0, 6, 2)))
        expected = {key: [1.0, 0.0] for key in ("q", "alpha", "beta")}
        for incorrect0, incorrect1 in product(range(missing[0] + 1), range(missing[1] + 1)):
            completed = cells + [[incorrect0, incorrect1], [missing[0] - incorrect0, missing[1] - incorrect1]]
            pairs = dict(
                q=(sum(completed[1]), sum(completed[0])),
                alpha=(completed[0, 1], completed[0, 0]),
                beta=(completed[1, 0], completed[1, 1]),
            )
            for key, (success, failure) in pairs.items():
                interval = beta_distribution.ppf([0.05, 0.95], 1 + success, 1 + failure)
                expected[key] = [min(expected[key][0], interval[0]), max(expected[key][1], interval[1])]
        actual = completion_intervals(cells, missing)
        for key in actual:
            assert actual[key] == pytest.approx(expected[key])


def test_crossed_missing_label_assignment_matters_and_pooling_is_disabled():
    rows = cells_records([[4, 1], [2, 10]])
    rows += [record(f"m0-{i}", accepted=False, correct=None) for i in range(6)]
    rows += [record(f"m1-{i}", accepted=True, correct=None) for i in range(6)]
    rows += cells_records([[20, 1], [1, 20]], prefix="peer", agent_id="peer")
    result = estimate_evidence(rows, **GROUP, pool_strength=1)
    assert result["pooling"]["enabled"] is False
    assert result["pooling"]["disabled_for_missing_or_noisy_labels"]
    all_bad_alpha_upper = beta_distribution.ppf(0.95, 1 + 1 + 6, 1 + 4 + 6)
    assert result["intervals"]["alpha"][1] > all_bad_alpha_upper
    assert result["counts"]["unresolved_accepted"] == 6
    assert result["missing_label_bound"] == pytest.approx([1 / 29, 7 / 29])


def test_hierarchical_transfer_is_opt_in_and_integrates_hyperparameter_uncertainty():
    own = cells_records([[2, 1], [2, 4]])
    peers = cells_records([[20, 1], [1, 100]], prefix="peer", agent_id="peer")
    unpooled = estimate_evidence(own + peers, **GROUP)
    own_only = estimate_evidence(own, **GROUP)
    assert unpooled["mean"] == own_only["mean"]
    pooled = estimate_evidence(own + peers, **GROUP, pool_strength=1)
    assert pooled["method"] == "hierarchical_beta_quadrature"
    assert pooled["pooling"]["peer_groups"] == 1
    assert pooled["mean"]["q"] > unpooled["mean"]["q"]
    # It must not act like adding 121 peer labels to the target's denominator.
    assert pooled["intervals"]["q"][1] - pooled["intervals"]["q"][0] > 0.15
    duplicated = estimate_evidence(own + peers + own, **GROUP, pool_strength=1)
    assert duplicated["mean"] == pooled["mean"]
    different_policy = [dict(r, policy_id="different") for r in peers]
    excluded = estimate_evidence(own + different_policy, **GROUP, pool_strength=1)
    assert excluded["mean"] == own_only["mean"]


def test_delivery_failures_reduce_reliability_even_with_perfect_delivered_work():
    own = cells_records([[0, 0], [0, 20]])
    failures = [record(f"f{i}", delivered=False, accepted=None, correct=None) for i in range(20)]
    first = estimate_evidence(own, **GROUP)
    second = estimate_evidence(own + failures, **GROUP)
    assert second["mean"]["q"] == first["mean"]["q"]
    assert second["mean"]["pi"] > first["mean"]["pi"]
    assert second["moments"]["accepted_correct"] < first["moments"]["accepted_correct"]


def test_reference_noise_paper_example_recovers_quality_and_false_acceptance():
    # Exact expected observed counts, N=10,000; q=.7, alpha=.02, beta=.05.
    # Correct references flip to incorrect with probability .02.
    rows = cells_records([[2947, 193], [343, 6517]], reference_error={"false_negative": 0.02})
    noisy = estimate_evidence(rows, **GROUP, seed=91)
    naive = estimate_evidence([{**r, "reference_error": None} for r in rows], **GROUP)
    assert naive["mean"]["alpha"] == pytest.approx(0.0615, abs=0.001)
    assert noisy["mean"]["alpha"] == pytest.approx(0.02, abs=0.004)
    assert noisy["mean"]["q"] == pytest.approx(0.7, abs=0.003)
    assert noisy["method"] == "reference_likelihood_quadrature_and_pattern_mixture"
    assert noisy["moments"]["accepted_correct"] == pytest.approx(0.665, abs=0.002)


def test_singular_reference_channel_and_uncertain_matrix_cannot_create_precision():
    rows = cells_records([[10, 10], [10, 10]], reference_error={"false_positive": 0.5, "false_negative": 0.5})
    singular = estimate_evidence(rows, **GROUP)
    assert singular["intervals"]["q"] == [0, 1]
    assert singular["intervals"]["alpha"] == [0, 1]
    assert singular["intervals"]["beta"] == [0, 1]
    uncertain = estimate_evidence(
        [dict(r, reference_error={"false_positive": [0.4, 0.6], "false_negative": [0.4, 0.6]}) for r in rows],
        **GROUP,
    )
    assert uncertain["intervals"]["q"] == [0, 1]


def test_pattern_mixture_unrestricted_when_all_labels_unresolved():
    result = pattern_mixture_bounds(w1=[0.4, 0.6], r0=[0, 0], r1=[0, 0], t0=[0.7, 0.9], t1=[0.7, 0.9])
    assert result == {"q": [0.0, 1.0], "alpha": [0.0, 1.0], "beta": [0.0, 1.0]}


def test_pattern_mixture_rectangle_bounds_random_interior_points():
    box = dict(w1=[0.3, 0.8], r0=[0.2, 0.9], r1=[0.4, 0.95], t0=[0.1, 0.5], t1=[0.7, 0.95])
    envelope = pattern_mixture_bounds(**box)
    rng = np.random.default_rng(92)
    for _ in range(200):
        w, r0, r1, t0, t1 = [rng.uniform(*interval) for interval in box.values()]
        v0, v1 = rng.random(2)
        y10 = (1 - w) * (r0 * t0 + (1 - r0) * v0)
        y11 = w * (r1 * t1 + (1 - r1) * v1)
        q = y10 + y11
        values = dict(q=q, alpha=(w - y11) / (1 - q), beta=y10 / q)
        for key, value in values.items():
            assert envelope[key][0] - 1e-12 <= value <= envelope[key][1] + 1e-12


def test_reference_error_is_conditional_on_actual_acceptance():
    rows = cells_records(
        [[20, 2], [2, 30]],
        reference_error={"by_decision": {"0": {"false_negative": 0.05}, "1": {"false_positive": 0.1}}},
    )
    result = estimate_evidence(rows, **GROUP)
    assert result["supported"]
    assert all(0 <= pair[0] <= pair[1] <= 1 for pair in result["intervals"].values())


@pytest.mark.parametrize(
    "error",
    [
        False,
        0,
        [],
        {"unknown": 0.1},
        {"by_decision": {"0": {}}},
        {"by_decision": {"0": {}, "1": {}}, "false_positive": 0.1},
        {"false_negative": [0, float("nan")]},
        {"false_positive": True},
    ],
)
def test_reference_validation_can_be_used_before_persisting_labels(error):
    with pytest.raises(ValueError):
        validate_reference_error(error)


@pytest.mark.parametrize(
    "change",
    [
        {"source": "self_report"},
        {"accepted": 0},
        {"agent_id": ""},
        {"audit_sampled": "true"},
        {"correct": 1},
        {"price": True},
    ],
)
def test_import_validator_rejects_malformed_records_before_storage(change):
    with pytest.raises(ValueError):
        validate_evidence_record(record(**change))


@pytest.mark.parametrize(
    "change",
    [
        {"delivered": 1},
        {"accepted": 1},
        {"correct": "true"},
        {"audit_sampled": 1},
        {"delivered": False},
        {"price": float("nan")},
        {"task_id": ""},
        {"reference_error": {"false_positive": [1, 0]}},
    ],
)
def test_malformed_evidence_fails_closed(change):
    with pytest.raises(ValueError):
        estimate_evidence([record(**change)], **GROUP)


@pytest.mark.parametrize("parameter", [{"level": 1}, {"pool_strength": -1}, {"seed": -1}])
def test_invalid_estimator_configuration(parameter):
    with pytest.raises(ValueError):
        estimate_evidence([], **GROUP, **parameter)
