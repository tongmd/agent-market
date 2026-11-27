"""Audit-based evidence for a declared execution, policy, and price regime.

Audits provide correctness labels; production acceptance is never treated as
correctness. Interval rectangles are sensitivity criteria, with no claim of
simultaneous or frequentist coverage. All priors and transfer choices appear
in the returned metadata.
"""

from __future__ import annotations

from collections import defaultdict
from itertools import product
import json
from math import isfinite

import numpy as np
from scipy.optimize import brentq
from scipy.special import betainc, betaln, logsumexp, roots_genlaguerre, xlogy
from scipy.stats import beta as beta_distribution

PRICE_SOURCES = frozenset({"production", "contingent_price_pilot", "contingent-price-pilot"})
EVIDENCE_SOURCES = PRICE_SOURCES | {"qualification", "fixed_fee_qualification", "fixed-fee-qualification"}
UNCERTAINTY_NOTE = (
    "Model-based marginal intervals and missing-label sensitivity envelopes; "
    "the rectangle has no asserted simultaneous or frequentist coverage."
)


def _interval(a: float, b: float, level: float) -> list[float]:
    tail = (1 - level) / 2
    return [float(beta_distribution.ppf(tail, a, b)), float(beta_distribution.ppf(1 - tail, a, b))]


def _hull(first: list[float], second: list[float]) -> list[float]:
    return [min(first[0], second[0]), max(first[1], second[1])]


def _counts(records: list[dict]) -> dict:
    cells = np.zeros((2, 2), dtype=int)
    missing = [0, 0]
    audits = []
    for record in records:
        if record["delivered"] and record.get("audit_sampled") is True:
            accepted = record.get("accepted")
            if accepted is None:
                continue  # The complete policy has not reached its terminal decision.
            audits.append(record)
            correct = record.get("correct")
            if correct is None:
                missing[int(accepted)] += 1
            else:
                cells[int(correct), int(accepted)] += 1
    return {
        "cells": cells,
        "missing": missing,
        "audits": audits,
        "delivered": sum(record["delivered"] for record in records),
        "failed": sum(not record["delivered"] for record in records),
    }


def _success_failure(cells: np.ndarray, parameter: str) -> tuple[int, int]:
    if parameter == "q":
        return int(cells[1].sum()), int(cells[0].sum())
    if parameter == "alpha":
        return int(cells[0, 1]), int(cells[0, 0])
    return int(cells[1, 0]), int(cells[1, 1])


def completion_intervals(cells: list | np.ndarray, missing: list[int], level: float = 0.9) -> dict:
    """Exact envelope of all accurate-label completions under Beta(1,1) priors.

    Beta quantiles increase with successes and decrease with failures. Each
    extremum below therefore equals exhaustive enumeration of all
    (missing[0]+1)*(missing[1]+1) allocations, including crossed allocations.
    This function is intentionally unpooled: unknown resolution mechanisms do
    not establish exchangeability for transfer from another executor.
    """
    cells = np.asarray(cells)
    if (
        cells.shape != (2, 2)
        or np.any(cells < 0)
        or np.any(cells != np.floor(cells))
        or not np.all(np.isfinite(cells))
    ):
        raise ValueError("cells must be a nonnegative integer 2 by 2 array")
    if len(missing) != 2 or any(isinstance(x, bool) or not isinstance(x, int) or x < 0 for x in missing):
        raise ValueError("missing requires two nonnegative integer counts")
    if not 0 < level < 1:
        raise ValueError("level must lie strictly between 0 and 1")
    n00, n01, n10, n11 = map(int, cells.flat)
    u0, u1 = missing
    n_good, n_bad = n10 + n11, n00 + n01
    return {
        "q": [
            _interval(1 + n_good, 1 + n_bad + u0 + u1, level)[0],
            _interval(1 + n_good + u0 + u1, 1 + n_bad, level)[1],
        ],
        "alpha": [_interval(1 + n01, 1 + n00 + u0, level)[0], _interval(1 + n01 + u1, 1 + n00, level)[1]],
        "beta": [_interval(1 + n10, 1 + n11 + u1, level)[0], _interval(1 + n10 + u0, 1 + n11, level)[1]],
    }


def _hierarchical_posterior(
    target: tuple[int, int],
    peers: list[tuple[int, int]],
    level: float,
    scale: float,
) -> tuple[float, list[float]]:
    """Integrate uncertain population mean and strength using quadrature.

    mu ~ Uniform(0,1); lambda ~ Gamma(shape=2, scale=scale).
    Each group likelihood is B(lambda*mu+s,lambda*(1-mu)+f) / B(...).
    The target is included once in that likelihood, then its conditional
    posterior is mixed over the resulting hyperposterior. This is integration
    of a hierarchical model, not empirical Bayes with reused target evidence.
    """
    mu_nodes, mu_weights = np.polynomial.legendre.leggauss(32)
    strength_nodes, strength_weights = roots_genlaguerre(32, 1)
    mu = ((mu_nodes + 1) / 2)[:, None]
    strength = (strength_nodes * scale)[None, :]
    a = (mu * strength).ravel()
    b = ((1 - mu) * strength).ravel()
    log_weights = np.log((mu_weights[:, None] / 2 * strength_weights[None, :]).ravel())
    for successes, failures in [target, *peers]:
        log_weights += betaln(a + successes, b + failures) - betaln(a, b)
    weights = np.exp(log_weights - logsumexp(log_weights))
    a = a + target[0]
    b = b + target[1]
    mean = float(np.dot(weights, a / (a + b)))

    def quantile(probability: float) -> float:
        return float(brentq(lambda x: np.dot(weights, betainc(a, b, x)) - probability, 0, 1))

    tail = (1 - level) / 2
    return mean, [quantile(tail), quantile(1 - tail)]


def _error_range(value: float | list, name: str) -> list[float]:
    pair = value if isinstance(value, (list, tuple)) else [value, value]
    if len(pair) != 2 or any(
        isinstance(x, bool) or not isinstance(x, (int, float)) or not isfinite(x) or not 0 <= x <= 1
        for x in pair
    ):
        raise ValueError(f"reference_error.{name} must be a probability or ordered probability pair")
    if pair[0] > pair[1]:
        raise ValueError(f"reference_error.{name} endpoints are reversed")
    return list(map(float, pair))


def validate_reference_error(error: dict | None) -> None:
    """Validate a stored calibration contract before admitting any labels."""
    if error is None:
        return
    if not isinstance(error, dict):
        raise ValueError("reference_error must be an object")
    allowed = {"false_positive", "false_negative", "by_decision"}
    if set(error) - allowed:
        raise ValueError("unknown reference_error fields")
    if "by_decision" in error:
        by_decision = error["by_decision"]
        if not isinstance(by_decision, dict) or set(by_decision) != {"0", "1"}:
            raise ValueError("reference_error.by_decision requires both '0' and '1'")
        if set(error) != {"by_decision"}:
            raise ValueError("use either a common reference channel or by_decision channels")
        for channel in by_decision.values():
            if not isinstance(channel, dict) or set(channel) - {"false_positive", "false_negative"}:
                raise ValueError("invalid decision-conditional reference error")
            validate_reference_error(channel)
    else:
        _error_range(error.get("false_positive", 0), "false_positive")
        _error_range(error.get("false_negative", 0), "false_negative")


def validate_evidence_record(record: dict) -> None:
    """Validate an external observation before it enters the evidence ledger.

    This checks structure, not provenance or assessor independence; the service
    must authorize the importer and prevent replacement of live task records.
    A present unaudited label is allowed but is never used by this estimator.
    """
    if not isinstance(record, dict):
        raise ValueError("evidence record must be an object")
    for name in ("task_id", "agent_id", "policy_id", "family", "difficulty", "configuration", "source"):
        if not isinstance(record.get(name), str) or not record[name].strip():
            raise ValueError(f"evidence record requires a nonempty {name}")
    if record["source"] not in EVIDENCE_SOURCES:
        raise ValueError(
            "unknown evidence source; declare production, contingent_price_pilot, or qualification"
        )
    price = record.get("price")
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not isfinite(price) or price < 0:
        raise ValueError("evidence requires a nonnegative finite price")
    if not isinstance(record.get("delivered"), bool):
        raise ValueError("delivered must be a boolean")
    for name in ("accepted", "correct"):
        if name not in record or (record[name] is not None and not isinstance(record[name], bool)):
            raise ValueError(f"{name} must be a boolean or null")
    if "audit_sampled" in record and not isinstance(record["audit_sampled"], bool):
        raise ValueError("audit_sampled must be a boolean")
    if not record["delivered"] and (record["correct"] is not None or record["accepted"] is True):
        raise ValueError("non-delivery cannot have a correctness label or acceptance")
    validate_reference_error(record.get("reference_error"))
    try:
        json.dumps(record, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("evidence must be finite JSON data") from exc


def _channel(record: dict) -> tuple[list[float], list[float]]:
    error = record.get("reference_error") or {}
    validate_reference_error(error)
    if "by_decision" in error:
        error = error["by_decision"][str(int(record["accepted"]))]
    return (
        _error_range(error.get("false_positive", 0), "false_positive"),
        _error_range(error.get("false_negative", 0), "false_negative"),
    )


def _reference_posterior(records: list[dict], level: float) -> tuple[np.ndarray, np.ndarray, list[float]]:
    """Resolved-stratum likelihood; matrix uncertainty enlarges its envelope.

    For interval-valued channels, the nominal uses the declared midpoint.
    The sensitivity set additionally inverts each channel's observed-label
    Beta interval over its entire matrix rectangle. This inversion has exact
    endpoint extrema away from singularity; crossing singularity returns the
    unrestricted correctness interval. Heterogeneous channels enter the
    likelihood separately, and their sensitivity intervals are enclosed.
    """
    grid = np.linspace(0, 1, 4097)
    log_likelihood = np.zeros_like(grid)
    batches = defaultdict(lambda: [0, 0])
    for record in records:
        if record.get("correct") is None:
            continue
        fp, fn = _channel(record)
        batches[tuple(fp + fn)][int(record["correct"])] += 1
    if not batches:
        return grid, np.full(len(grid), 1 / len(grid)), [0.0, 1.0]
    uncertain = []
    for key, (n0, n1) in batches.items():
        fp, fn = key[:2], key[2:]
        midpoint_fp, midpoint_fn = sum(fp) / 2, sum(fn) / 2
        observed_probability = np.clip(midpoint_fp + (1 - midpoint_fp - midpoint_fn) * grid, 0, 1)
        log_likelihood += xlogy(n1, observed_probability) + xlogy(n0, 1 - observed_probability)
        if fp[0] != fp[1] or fn[0] != fn[1]:
            if fp[0] + fn[0] <= 1 <= fp[1] + fn[1]:
                uncertain.append([0.0, 1.0])
            else:
                observed_interval = _interval(n1 + 1, n0 + 1, level)
                inverse = [(z - f) / (1 - f - n) for z, f, n in product(observed_interval, fp, fn)]
                lo, hi = max(0.0, min(inverse)), min(1.0, max(inverse))
                uncertain.append([lo, hi] if lo <= hi else [0.0, 1.0])
        elif abs(1 - fp[0] - fn[0]) < 1e-12:
            uncertain.append([0.0, 1.0])
    log_likelihood[[0, -1]] += np.log(0.5)  # Trapezoidal quadrature, uniform prior.
    normalizer = logsumexp(log_likelihood)
    if not np.isfinite(normalizer):
        # The claimed reference channel makes its actual observations impossible.
        raise ValueError("reference channel assigns zero probability to observed labels")
    weights = np.exp(log_likelihood - normalizer)
    cumulative = np.cumsum(weights)
    tail = (1 - level) / 2
    interval = [float(np.interp(tail, cumulative, grid)), float(np.interp(1 - tail, cumulative, grid))]
    for other in uncertain:
        interval = _hull(interval, other)
    return grid, weights, interval


def pattern_mixture_bounds(
    *,
    w1: list[float],
    r0: list[float],
    r1: list[float],
    t0: list[float],
    t1: list[float],
) -> dict:
    """Project the primitive rectangle and unrestricted unresolved labels.

    These are exact extrema over this rectangle: the cell masses are
    multilinear and their ratios are coordinatewise linear-fractional.
    Empty conditioning events leave the conditional error rate unrestricted.
    """
    intervals = (w1, r0, r1, t0, t1, [0.0, 1.0], [0.0, 1.0])
    for interval in intervals:
        _error_range(interval, "primitive_interval")
    result = {k: [1.0, 0.0] for k in ("q", "alpha", "beta")}
    for accepted, resolved0, resolved1, correct0, correct1, unknown0, unknown1 in product(*intervals):
        y10 = (1 - accepted) * (resolved0 * correct0 + (1 - resolved0) * unknown0)
        y11 = accepted * (resolved1 * correct1 + (1 - resolved1) * unknown1)
        y00, y01 = max(0.0, 1 - accepted - y10), max(0.0, accepted - y11)
        q = y10 + y11
        points = {
            "q": [q, q],
            "alpha": [y01 / (y00 + y01)] * 2 if y00 + y01 > 0 else [0.0, 1.0],
            "beta": [y10 / q] * 2 if q > 0 else [0.0, 1.0],
        }
        for key in result:
            result[key] = _hull(result[key], points[key])
    return {k: [max(0.0, v[0]), min(1.0, v[1])] for k, v in result.items()}


def _noisy_estimate(counts: dict, level: float, seed: int) -> tuple[dict, dict, dict]:
    audits = counts["audits"]
    records0 = [r for r in audits if not r["accepted"]]
    records1 = [r for r in audits if r["accepted"]]
    total0, total1 = len(records0), len(records1)
    grid0, weights0, interval0 = _reference_posterior(records0, level)
    grid1, weights1, interval1 = _reference_posterior(records1, level)
    unresolved0, unresolved1 = counts["missing"]
    resolved0, resolved1 = total0 - unresolved0, total1 - unresolved1
    intervals = pattern_mixture_bounds(
        w1=_interval(1 + total1, 1 + total0, level),
        r0=_interval(1 + resolved0, 1 + unresolved0, level),
        r1=_interval(1 + resolved1, 1 + unresolved1, level),
        t0=interval0,
        t1=interval1,
    )
    # Independent posterior factors for observed A and correctness conditional
    # on A. The nominal assumes outcome-independent resolution within A.
    rng = np.random.default_rng(seed)
    w = rng.beta(1 + total1, 1 + total0, 16384)
    t0 = rng.choice(grid0, 16384, p=weights0)
    t1 = rng.choice(grid1, 16384, p=weights1)
    theta10, theta11 = (1 - w) * t0, w * t1
    theta01 = w * (1 - t1)
    quality = theta10 + theta11
    alpha = np.divide(theta01, 1 - quality, out=np.full_like(w, 0.5), where=quality < 1)
    beta = np.divide(theta10, quality, out=np.full_like(w, 0.5), where=quality > 0)
    samples = {"q": quality, "alpha": alpha, "beta": beta}
    tail = (1 - level) / 2
    for key in intervals:
        intervals[key] = _hull(intervals[key], np.quantile(samples[key], [tail, 1 - tail]).tolist())
    mean_w = (1 + total1) / (2 + total0 + total1)
    mean_t1 = float(np.dot(grid1, weights1))
    masses = {"accepted_correct": mean_w * mean_t1, "accepted_incorrect": mean_w * (1 - mean_t1)}
    return {k: float(v.mean()) for k, v in samples.items()}, intervals, masses


def estimate_evidence(
    records: list[dict],
    *,
    agent_id: str,
    policy_id: str,
    family: str,
    difficulty: str,
    configuration: str,
    price_band: list[float],
    level: float = 0.90,
    seed: int = 0,
    pool_strength: float = 0,
) -> dict:
    """Estimate only a frozen, comparable production-price group.

    Positive ``pool_strength`` explicitly opts into exchangeability among
    agents in that group. It is the scale of a Gamma(2, scale) hyperprior,
    not a fixed pseudo-count. Pooling is disabled with missing or noisy
    labels, where the separate sensitivity model is used. Qualification
    exercises cannot create production-price support.

    A delivered attempt without a completed acceptance decision disables
    production support for this stratum. Verification completion probability
    is not yet separately modeled; such failures must not vanish into the
    resolved-only quality estimates. Admit a replacement policy/configuration
    and gather funded pilot evidence to restore support after remediation.
    """
    if isinstance(level, bool) or not isinstance(level, (int, float)) or not 0 < level < 1:
        raise ValueError("level must lie strictly between 0 and 1")
    if (
        isinstance(pool_strength, bool)
        or not isinstance(pool_strength, (int, float))
        or not isfinite(pool_strength)
        or pool_strength < 0
    ):
        raise ValueError("pool_strength must be finite and nonnegative")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a nonnegative integer")
    if not isinstance(price_band, (list, tuple)) or len(price_band) != 2:
        raise ValueError("price_band requires two endpoints")
    if (
        any(
            isinstance(x, bool) or not isinstance(x, (int, float)) or not isfinite(x) or x < 0
            for x in price_band
        )
        or price_band[0] > price_band[1]
    ):
        raise ValueError("price_band must contain ordered nonnegative finite prices")
    unique = {}
    duplicate_count = 0
    for record in records:
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("task_id"), str)
            or not record["task_id"]
        ):
            raise ValueError("each evidence record requires a nonempty task_id")
        identifier = record["task_id"]
        canonical = json.dumps(record, sort_keys=True, allow_nan=False)
        if identifier in unique:
            if unique[identifier][0] != canonical:
                raise ValueError(f"conflicting evidence for task {identifier}")
            duplicate_count += 1
            continue
        unique[identifier] = (canonical, record)
    comparable = []
    grouping = dict(policy_id=policy_id, family=family, difficulty=difficulty, configuration=configuration)
    for _, record in unique.values():
        if any(record.get(key) != value for key, value in grouping.items()):
            continue
        if record.get("source") not in PRICE_SOURCES or record.get("authorized", True) is not True:
            continue
        price = record.get("price")
        if isinstance(price, bool) or not isinstance(price, (int, float)) or not isfinite(price) or price < 0:
            raise ValueError("production evidence requires a nonnegative finite price")
        if not price_band[0] <= price <= price_band[1]:
            continue
        validate_evidence_record(record)
        comparable.append(record)
    target = [r for r in comparable if r.get("agent_id") == agent_id]
    counts = _counts(target)
    verification_failures = sum(r["delivered"] and r["accepted"] is None for r in target)
    cells, missing = counts["cells"], counts["missing"]
    delivered, failed = counts["delivered"], counts["failed"]
    mean = {"pi": (1 + failed) / (2 + failed + delivered)}
    intervals = {"pi": _interval(1 + failed, 1 + delivered, level)}
    noisy = any(r.get("reference_error") for r in counts["audits"] if r.get("correct") is not None)
    peers = []
    if pool_strength and not noisy and not sum(missing) and not verification_failures:
        by_agent = defaultdict(list)
        for record in comparable:
            if record.get("agent_id") != agent_id:
                by_agent[record.get("agent_id")].append(record)
        for peer_records in by_agent.values():
            peer = _counts(peer_records)
            if (
                peer["cells"].sum()
                and not sum(peer["missing"])
                and not any(r.get("reference_error") for r in peer["audits"])
                and not any(r["delivered"] and r["accepted"] is None for r in peer_records)
            ):
                peers.append(peer["cells"])
    if noisy:
        nominal, sensitive, masses = _noisy_estimate(counts, level, seed)
        mean.update(nominal)
        intervals.update(sensitive)
        method = "reference_likelihood_quadrature_and_pattern_mixture"
    else:
        for parameter in ("q", "alpha", "beta"):
            successes, failures = _success_failure(cells, parameter)
            if peers:
                mean[parameter], intervals[parameter] = _hierarchical_posterior(
                    (successes, failures),
                    [_success_failure(p, parameter) for p in peers],
                    level,
                    pool_strength,
                )
            else:
                mean[parameter] = (1 + successes) / (2 + successes + failures)
                intervals[parameter] = _interval(1 + successes, 1 + failures, level)
        if sum(missing):
            completion = completion_intervals(cells, missing, level)
            for parameter in completion:
                intervals[parameter] = _hull(intervals[parameter], completion[parameter])
        masses = {
            "accepted_correct": mean["q"] * (1 - mean["beta"]),
            "accepted_incorrect": (1 - mean["q"]) * mean["alpha"],
        }
        method = "hierarchical_beta_quadrature" if peers else "independent_beta"
        if sum(missing):
            method += "_exact_completion_envelope"
    if not target:
        intervals = {k: [0.0, 1.0] for k in ("pi", "q", "alpha", "beta")}
    if verification_failures:
        for parameter in ("q", "alpha", "beta"):
            intervals[parameter] = [0.0, 1.0]
        method += "_unresolved_verification_completion"
    delta = 1 - mean["pi"]
    moments = {"delivered": delta, **{k: delta * v for k, v in masses.items()}}
    resolved = int(cells.sum())
    sampled = resolved + sum(missing)
    observed_prices = sorted({r["price"] for r in target})
    return {
        "mean": mean,
        "intervals": intervals,
        "moments": moments,
        "supported": bool(target and resolved and not verification_failures),
        "support_reason": (
            "unresolved_verification_completion"
            if verification_failures
            else "no_production_price_support"
            if not target
            else "no_independent_resolved_audits"
            if not resolved
            else None
        ),
        "verification_failure_count": verification_failures,
        "price_supported": bool(target),
        "supported_price_band": list(price_band),
        "observed_prices": observed_prices,
        "method": method,
        "level": level,
        "seed": seed,
        "group": dict(agent_id=agent_id, **grouping, price_band=list(price_band)),
        "counts": {
            "attempts": len(target),
            "delivered": delivered,
            "non_delivery": failed,
            "verification_failure_count": verification_failures,
            "sampled_audits": sampled,
            "resolved_audits": resolved,
            "unresolved_rejected": missing[0],
            "unresolved_accepted": missing[1],
            "cells": cells.tolist(),
            "duplicates_removed": duplicate_count,
            "pending_audits": sum(
                r["delivered"] and r.get("audit_sampled") is True and r.get("accepted") is None
                for r in target
            ),
        },
        "pooling": {
            "enabled": bool(peers),
            "peer_groups": len(peers),
            "requested_scale": pool_strength,
            "hyperprior": "mu~Beta(1,1), lambda~Gamma(shape=2, scale=requested_scale)",
            "quadrature_nodes_per_dimension": 32 if peers else 0,
            "assumption": "exchangeability within the declared policy/configuration/price group; opt-in only",
            "disabled_for_missing_or_noisy_labels": bool(pool_strength and (sum(missing) or noisy)),
            "disabled_for_verification_failure": bool(pool_strength and verification_failures),
        },
        "nominal_assumption": (
            "Reference channel is calibrated; resolution is independent of correctness conditional on final acceptance."
            if noisy
            else "Accurate reference labels; substantive resolution is independent of correctness and acceptance."
        ),
        "missing_label_bound": (
            [float(cells[0, 1] / sampled), float((cells[0, 1] + missing[1]) / sampled)]
            if sampled and not noisy
            else None
        ),
        "uncertainty_note": UNCERTAINTY_NOTE,
        "verification_completion_note": (
            "Verification completion probability is not separately modeled. An unresolved delivered "
            "attempt disables production support in this stratum; remediate through an admitted "
            "replacement policy/configuration and funded pilots."
        ),
    }
