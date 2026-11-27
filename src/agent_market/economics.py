"""Acceptance-contingent procurement scores, with explicit outside options.

The lower score is the exact minimum over the supplied rectangle. It is a
stress criterion, not a confidence bound or a posterior quantile of utility.
"""

from __future__ import annotations

from itertools import product
from math import isfinite
from typing import Any

PARAMETERS = ("pi", "q", "alpha", "beta")


def _number(value: Any, name: str, *, nonnegative: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    result = float(value)
    if not isfinite(result) or (nonnegative and result < 0):
        raise ValueError(f"{name} must be finite" + (" and nonnegative" if nonnegative else ""))
    return result


def _probability(value: Any, name: str) -> float:
    result = _number(value, name)
    if not 0 <= result <= 1:
        raise ValueError(f"{name} must lie in [0, 1]")
    return result


def buyer_utility(
    *,
    pi: float,
    q: float,
    alpha: float,
    beta: float,
    price: float,
    value: float,
    loss: float,
    fee: float,
    preparation: float = 0,
) -> float:
    """Expected buyer utility; verification is charged only upon delivery."""
    pi, q, alpha, beta = (_probability(v, name) for name, v in zip(PARAMETERS, (pi, q, alpha, beta)))
    price, value, loss, fee, preparation = (
        _number(v, name, nonnegative=True)
        for name, v in zip(
            ("price", "value", "loss", "fee", "preparation"),
            (price, value, loss, fee, preparation),
        )
    )
    return (1 - pi) * (
        q * (1 - beta) * (value - price) - (1 - q) * alpha * (loss + price) - fee
    ) - preparation


def score_offer(
    estimate: dict,
    *,
    price: float,
    value: float,
    loss: float,
    fee: float,
    preparation: float = 0,
    outside: float = 0,
    tolerance: float = 0,
    cap: float | None = None,
    cash_preparation: float = 0,
) -> dict:
    """Evaluate one frozen executor/policy/price offer.

    ``moments`` optionally carries integrated unconditional accepted-correct
    and accepted-incorrect masses. This preserves posterior dependence when
    an estimator uses a joint reference-error model. Without it, ``mean`` is
    explicitly a plug-in calculation. ``cap=None`` omits a cash limit for
    standalone analysis; the service always supplies the buyer's cash cap.
    """
    price, value, loss, fee, preparation, cash_preparation, tolerance = (
        _number(v, name, nonnegative=True)
        for name, v in zip(
            ("price", "value", "loss", "fee", "preparation", "cash_preparation", "tolerance"),
            (price, value, loss, fee, preparation, cash_preparation, tolerance),
        )
    )
    outside = _number(outside, "outside")
    if cap is not None:
        cap = _number(cap, "cap", nonnegative=True)
    if cash_preparation > preparation:
        raise ValueError("cash_preparation cannot exceed total preparation")
    try:
        means = {name: _probability(estimate["mean"][name], name) for name in PARAMETERS}
        bounds = {}
        for name in PARAMETERS:
            pair = estimate["intervals"][name]
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise ValueError(f"{name} interval requires two endpoints")
            lo, hi = (_probability(x, name) for x in pair)
            if lo > hi:
                raise ValueError(f"{name} interval endpoints are reversed")
            bounds[name] = (lo, hi)
    except (KeyError, TypeError) as exc:
        raise ValueError("estimate must contain mean and intervals for pi, q, alpha, beta") from exc

    terms = dict(price=price, value=value, loss=loss, fee=fee, preparation=preparation)
    vertices = [dict(zip(PARAMETERS, corner)) for corner in product(*(bounds[k] for k in PARAMETERS))]
    utilities = [buyer_utility(**corner, **terms) for corner in vertices]
    worst = min(range(len(utilities)), key=utilities.__getitem__)
    lower = utilities[worst]
    if "moments" in estimate:
        try:
            m = estimate["moments"]
            delivered, good, bad = (
                _probability(m[key], key) for key in ("delivered", "accepted_correct", "accepted_incorrect")
            )
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid integrated utility moments") from exc
        if good + bad > delivered + 1e-12:
            raise ValueError("accepted masses cannot exceed delivery probability")
        mean = good * (value - price) - bad * (loss + price) - delivered * fee - preparation
        mean_method = "integrated_moments"
    else:
        mean = buyer_utility(**means, **terms)
        mean_method = "primitive_mean_plugin"
    gap = max(0.0, mean - lower)
    cash_required = price + fee + cash_preparation
    reasons = []
    if estimate.get("supported") is not True:
        reasons.append("unsupported_evidence")
    support = estimate.get("supported_price_band")
    if support is not None:
        if not isinstance(support, (list, tuple)) or len(support) != 2:
            raise ValueError("supported_price_band requires two endpoints")
        lo, hi = (_number(v, "supported_price_band", nonnegative=True) for v in support)
        if lo > hi:
            raise ValueError("supported_price_band endpoints are reversed")
        if not lo <= price <= hi:
            reasons.append("unsupported_price")
    if cap is not None and cash_required > cap:
        reasons.append("cash_cap")
    if gap > tolerance:
        reasons.append("uncertainty_gap")
    if lower <= outside:
        reasons.append("outside_option")
    return {
        "mean": mean,
        "lower": lower,
        "gap": gap,
        "eligible": not reasons,
        "reasons": reasons,
        "cash_required": cash_required,
        "worst_case": vertices[worst],
        "mean_method": mean_method,
        "criterion": "minimum_over_marginal_interval_rectangle",
    }
