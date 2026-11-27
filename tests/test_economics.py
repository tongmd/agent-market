from itertools import product
import random

import pytest

from agent_market.economics import buyer_utility, score_offer


def estimate(**overrides):
    means = dict(pi=0.0, q=0.7, alpha=0.02, beta=0.05)
    means.update(overrides)
    return {
        "mean": means,
        "intervals": {k: [v, v] for k, v in means.items()},
        "supported": True,
        "supported_price_band": [25, 50],
    }


@pytest.mark.parametrize(
    "q,price,alpha,fee,expected",
    [
        (0.9, 50, 0.30, 2, 33.25),
        (0.9, 50, 0.02, 8, 34.25),
        (0.7, 30, 0.30, 2, 23.85),
        (0.7, 30, 0.02, 8, 37.17),
    ],
)
def test_paper_joint_executor_policy_calculation(q, price, alpha, fee, expected):
    assert buyer_utility(
        pi=0, q=q, alpha=alpha, beta=0.05, price=price, value=100, loss=200, fee=fee
    ) == pytest.approx(expected)


def test_price_effort_counterexample():
    high = buyer_utility(pi=0, q=0.7, alpha=0.02, beta=0.05, price=25, value=100, loss=200, fee=8)
    low = buyer_utility(pi=0, q=0.5, alpha=0.02, beta=0.05, price=25, value=100, loss=200, fee=8)
    assert high == pytest.approx(40.525)
    assert low == pytest.approx(25.375)
    threshold = (15 - 10) / ((1 - 0.02 - 0.05) * (0.7 - 0.5))
    assert threshold == pytest.approx(26.8817204301)
    high_executor = (0.7 * 0.95 + 0.3 * 0.02) * 25 - 15
    low_executor = (0.5 * 0.95 + 0.5 * 0.02) * 25 - 10
    assert low_executor > high_executor


def test_nondelivery_changes_winner_and_charges_no_verification_fee():
    terms = dict(q=0.7, alpha=0.02, beta=0.05, price=30, value=100, loss=200, fee=8)
    assert buyer_utility(pi=0.1, **terms) == pytest.approx(33.453)
    assert buyer_utility(pi=1, preparation=3, **terms) == -3


def test_minimum_is_not_always_at_largest_nondelivery_probability():
    evidence = estimate(q=0, alpha=1)
    evidence["intervals"]["pi"] = [0.1, 0.9]
    result = score_offer(evidence, price=30, value=100, loss=200, fee=8, tolerance=1000)
    assert result["worst_case"]["pi"] == 0.1
    assert result["lower"] == pytest.approx(0.9 * (-230 - 8))


def test_corner_minimum_bounds_every_interior_point_randomized():
    rng = random.Random(421)
    for _ in range(24):
        evidence = estimate()
        for key in evidence["intervals"]:
            lo, hi = sorted([rng.random(), rng.random()])
            evidence["intervals"][key] = [lo, hi]
            evidence["mean"][key] = (lo + hi) / 2
        terms = dict(
            price=30,
            value=rng.uniform(0, 100),
            loss=rng.uniform(0, 200),
            fee=rng.uniform(0, 10),
            preparation=2,
        )
        result = score_offer(evidence, **terms, tolerance=1000)
        for interior in product(*[[lo, (lo + hi) / 2, hi] for lo, hi in evidence["intervals"].values()]):
            point = dict(zip(evidence["intervals"], interior))
            assert buyer_utility(**point, **terms) >= result["lower"] - 1e-10


def test_all_gates_report_separately_and_equality_with_outside_rejects():
    evidence = estimate()
    evidence["supported"] = False
    evidence["intervals"]["q"] = [0.1, 0.9]
    result = score_offer(
        evidence,
        price=20,
        value=100,
        loss=200,
        fee=8,
        preparation=5,
        cash_preparation=2,
        cap=29,
        tolerance=0,
        outside=0,
    )
    assert set(result["reasons"]) == {
        "unsupported_evidence",
        "unsupported_price",
        "cash_cap",
        "uncertainty_gap",
        "outside_option",
    }
    point = score_offer(
        estimate(), price=30, value=100, loss=200, fee=8, cap=38, tolerance=0, outside=37.17 + 1e-10
    )
    assert not point["eligible"]
    assert point["reasons"] == ["outside_option"]


def test_only_cash_component_is_reserved_but_all_preparation_reduces_utility():
    result = score_offer(
        estimate(), price=30, value=100, loss=200, fee=8, preparation=10, cash_preparation=2, cap=40
    )
    assert result["eligible"]
    assert result["cash_required"] == 40
    assert result["lower"] == pytest.approx(27.17)


def test_integrated_moments_preserve_dependence():
    evidence = estimate()
    evidence["moments"] = dict(delivered=0.8, accepted_correct=0.6, accepted_incorrect=0.1)
    result = score_offer(evidence, price=30, value=100, loss=200, fee=8, tolerance=100)
    assert result["mean"] == pytest.approx(0.6 * 70 - 0.1 * 230 - 0.8 * 8)
    assert result["mean_method"] == "integrated_moments"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, True, "30"])
def test_invalid_price_rejected(bad):
    with pytest.raises(ValueError):
        score_offer(estimate(), price=bad, value=100, loss=200, fee=8)


@pytest.mark.parametrize("key,value", [("pi", -0.1), ("q", 1.1), ("alpha", float("nan")), ("beta", True)])
def test_invalid_probability_rejected(key, value):
    with pytest.raises(ValueError):
        score_offer(estimate(**{key: value}), price=30, value=100, loss=200, fee=8)


def test_invalid_interval_moments_and_preparation_rejected():
    evidence = estimate()
    evidence["intervals"]["q"] = [0.9, 0.1]
    with pytest.raises(ValueError, match="reversed"):
        score_offer(evidence, price=30, value=100, loss=200, fee=8)
    evidence = estimate()
    evidence["moments"] = dict(delivered=0.1, accepted_correct=0.1, accepted_incorrect=0.1)
    with pytest.raises(ValueError, match="accepted masses"):
        score_offer(evidence, price=30, value=100, loss=200, fee=8)
    with pytest.raises(ValueError, match="cash_preparation"):
        score_offer(estimate(), price=30, value=100, loss=200, fee=8, cash_preparation=2)
