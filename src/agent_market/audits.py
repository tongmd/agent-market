"""Independent operational replay and committed, domain-separated sampling."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
from fractions import Fraction

from .verification import NON_REPLAYABLE, artifact_digest, check_kind, run_checks, validate_report


def _text(value: str, name: str) -> bytes:
    if type(value) is not str or not value or len(value) > 4096:
        raise ValueError(f"{name} must be a nonempty string of at most 4096 characters")
    try:
        return value.encode("utf-8")
    except UnicodeError as exc:
        raise ValueError(f"{name} must be valid UTF-8") from exc


def commitment(seed: str) -> str:
    """Publish before bidding; seed entropy and later reveal belong to service."""
    return hashlib.sha256(b"agent-market/audit-commitment/v1\x00" + _text(seed, "seed")).hexdigest()


def sample(seed: str, task_id: str, kind: str, rate: float) -> bool:
    """Separate operational/substantive draws without floating-point cutoffs.

    This is unpredictable only while a sufficiently random seed remains secret.
    A commitment alone cannot prevent seed grinding or selective non-reveal by
    an untrusted platform. Deployments needing that guarantee need public entropy.
    """
    key = _text(seed, "seed")
    _text(task_id, "task_id")
    _text(kind, "kind")
    if type(rate) not in (int, float) or not 0 <= rate <= 1 or not math.isfinite(rate):
        raise ValueError("Audit rate must be a finite number between 0 and 1")
    message = json.dumps(
        ["agent-market/audit-sample/v1", task_id, kind], ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    draw = int.from_bytes(hmac.new(key, message, hashlib.sha256).digest(), "big")
    fraction = Fraction(str(rate))
    return draw * fraction.denominator < fraction.numerator * (1 << 256)


def audit_report(artifact: dict, policy: dict, report: dict) -> dict:
    """Find established protocol/replay violations without conflating uncertainty.

    `valid=None` means the available replay cannot establish report validity.
    It must not trigger automatic collateral forfeiture. `valid=True` establishes
    reproducibility under this deterministic policy, not substantive correctness.
    """
    replay = run_checks(artifact, policy)
    try:
        validate_report(report, artifact, policy)
    except ValueError as exc:
        return {"valid": False, "status": "invalid", "reasons": [str(exc)], "replay": replay}
    original = {check["id"]: check for check in report["checks"]}
    policies = {check["id"]: check for check in policy["checks"]}
    reasons, unresolved = [], []
    for check in replay["checks"]:
        identifier = check["id"]
        if check_kind(policies[identifier]) in NON_REPLAYABLE:
            unresolved.append(identifier)
            continue
        claimed = original[identifier]
        if claimed["status"] != check["status"]:
            reasons.append(f"{identifier}: claimed {claimed['status']}; replay returned {check['status']}")
        if artifact_digest(claimed["evidence"]) != artifact_digest(check["evidence"]):
            reasons.append(f"{identifier}: evidence differs from deterministic replay")
    if reasons:
        return {"valid": False, "status": "invalid", "reasons": reasons, "replay": replay}
    if unresolved:
        return {
            "valid": None,
            "status": "inconclusive",
            "reasons": [
                "Independent execution evidence or adjudication required for: " + ", ".join(unresolved)
            ],
            "replay": replay,
        }
    return {"valid": True, "status": "valid", "reasons": [], "replay": replay}
