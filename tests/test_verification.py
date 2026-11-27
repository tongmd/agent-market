import copy
import json
from pathlib import Path

import pytest

from agent_market.verification import (
    MAX_JSON_BYTES,
    artifact_digest,
    policy_digest,
    run_checks,
    validate_policy,
    validate_report,
)


def policy(*checks):
    return {"name": "test-policy", "checks": list(checks)}


def test_artifact_digest_is_stable_and_covers_content():
    assert artifact_digest({"a": 1, "b": ["中文", None]}) == artifact_digest({"b": ["中文", None], "a": 1})
    assert artifact_digest({"a": 1}) != artifact_digest({"a": True})
    assert artifact_digest({"a": 1}) != artifact_digest({"a": 2})


@pytest.mark.parametrize(
    "artifact", [[], {1: "invalid"}, {"x": float("nan")}, {"x": float("inf")}, {"x": (1,)}, {"x": "\ud800"}]
)
def test_digest_rejects_non_json(artifact):
    with pytest.raises(ValueError):
        artifact_digest(artifact)


def test_digest_bounded_size_depth_and_cycles():
    with pytest.raises(ValueError, match="byte limit"):
        artifact_digest({"huge": "x" * MAX_JSON_BYTES})
    tree = {}
    tree["self"] = tree
    with pytest.raises(ValueError, match="depth"):
        artifact_digest(tree)


def test_all_checks_attempted_failure_precedes_outage():
    p = policy(
        {"id": "bad", "kind": "equals", "path": "/answer", "expected": 42},
        {"id": "external", "kind": "external"},
        {"id": "last", "kind": "exists", "path": "/answer"},
    )
    report = run_checks({"answer": 0}, p)
    assert [c["status"] for c in report["checks"]] == ["fail", "inconclusive", "pass"]
    assert report["decision"] == "reject"
    assert report["valid"] is True
    validate_report(report, {"answer": 0}, p)


def test_inconclusive_and_optional_checks():
    p = policy(
        {"id": "present", "kind": "exists", "path": "/x"},
        {"id": "optional", "kind": "external", "required": False},
    )
    assert run_checks({"x": 2}, p)["decision"] == "accept"
    p["checks"][1]["required"] = True
    assert run_checks({"x": 2}, p)["decision"] == "inconclusive"


@pytest.mark.parametrize(
    "value,expected,status",
    [
        (True, 1, "fail"),
        ([True], [1], "fail"),
        ({"x": False}, {"x": 0}, "fail"),
        (1, 1.0, "pass"),
        (None, None, "pass"),
    ],
)
def test_json_equality_has_distinct_boolean_type(value, expected, status):
    report = run_checks(
        {"x": value}, policy({"id": "eq", "kind": "equals", "path": "/x", "expected": expected})
    )
    assert report["checks"][0]["status"] == status


def test_json_pointers_escaped_and_array_and_null():
    p = policy(
        {"id": "escaped", "kind": "equals", "path": "/a~1b/~0key/0", "expected": 7},
        {"id": "nullable", "kind": "exists", "path": "/null", "not_null": False},
        {"id": "missing", "kind": "exists", "path": "/missing", "required": False},
        {"id": "bad-index", "kind": "exists", "path": "/a~1b/~0key/00", "required": False},
    )
    report = run_checks({"a/b": {"~key": [7]}, "null": None}, p)
    assert [c["status"] for c in report["checks"]] == ["pass", "pass", "fail", "fail"]
    assert report["decision"] == "accept"


@pytest.mark.parametrize(
    "value,expected",
    [(0, "pass"), (1, "pass"), (0.5, "pass"), (-0.1, "fail"), (True, "fail"), ("0.5", "fail")],
)
def test_numeric_range(value, expected):
    p = policy({"id": "score", "kind": "range", "path": "/score", "min": 0, "max": 1})
    assert run_checks({"score": value}, p)["checks"][0]["status"] == expected


def test_schema_subset_nested_and_boolean_number_distinction():
    schema = {
        "type": "object",
        "required": ["scores"],
        "additionalProperties": False,
        "properties": {
            "scores": {
                "type": "array",
                "minItems": 1,
                "maxItems": 3,
                "items": {"type": "integer", "minimum": 0, "maximum": 4},
            }
        },
    }
    p = policy({"id": "schema", "kind": "schema", "schema": schema})
    assert run_checks({"scores": [0, 4]}, p)["decision"] == "accept"
    report = run_checks({"scores": [True, 5], "extra": 2}, p)
    assert report["decision"] == "reject"
    assert len(report["checks"][0]["evidence"]["errors"]) == 3
    assert run_checks({}, p)["decision"] == "reject"


def test_schema_const_enum_and_strings():
    p = policy(
        {
            "id": "schema",
            "kind": "schema",
            "path": "/value",
            "schema": {"type": "string", "minLength": 2, "maxLength": 4, "enum": ["okay", "no"]},
        }
    )
    assert run_checks({"value": "okay"}, p)["decision"] == "accept"
    assert run_checks({"value": "n"}, p)["decision"] == "reject"
    assert run_checks({"value": "fail"}, p)["decision"] == "reject"


@pytest.mark.parametrize(
    "check",
    [
        {"id": "x", "kind": "regex", "pattern": "(a+)+$"},
        {"id": "x", "kind": "range"},
        {"id": "x", "kind": "range", "min": True},
        {"id": "x", "kind": "range", "min": 4, "max": 2},
        {"id": "x", "kind": "equals"},
        {"id": "x", "kind": "contains"},
        {"id": "x", "kind": "exists", "path": "answer"},
        {"id": "x", "kind": "exists", "path": "/~2"},
        {"id": "x", "kind": "exists", "required": 1},
        {"id": "x", "kind": "exists", "not_null": 1},
        {"id": "x", "kind": "exists", "required": False},
        {"id": "x", "kind": "exists", "typo": 1},
        {"id": "x", "kind": "schema", "schema": {"pattern": "(a+)+$"}},
        {"id": "x", "kind": "schema", "schema": {"$ref": "https://invalid.example/"}},
        {"id": "x", "kind": "schema", "schema": {"additionalProperties": {"type": "string"}}},
        {"id": "x", "kind": "webhook_trace", "required_modes": []},
    ],
)
def test_policy_rejects_ambiguous_or_unsafe_checks(check):
    with pytest.raises(ValueError):
        validate_policy(policy(check))


def test_policy_requires_unique_checks():
    with pytest.raises(ValueError):
        validate_policy(policy())
    check = {"id": "x", "kind": "exists"}
    with pytest.raises(ValueError):
        validate_policy(policy(check, check))


def test_report_validation_does_not_certify_truth():
    artifact = {"answer": 0}
    p = policy({"id": "answer", "kind": "equals", "path": "/answer", "expected": 42})
    forged = run_checks(artifact, p)
    forged["checks"][0]["status"] = "pass"
    forged["checks"][0]["evidence"] = {"path": "/answer", "matched": True}
    forged["decision"] = "accept"
    validate_report(forged, artifact, p)  # Replaying is a separate responsibility.


@pytest.mark.parametrize(
    "mutation",
    [
        lambda r: r.update(artifact_sha256="0" * 64),
        lambda r: r.update(policy_sha256="0" * 64),
        lambda r: r.update(decision="reject"),
        lambda r: r.update(valid=False),
        lambda r: r.update(checks=[]),
        lambda r: r["checks"][0].update(status="success"),
        lambda r: r["checks"][0].update(id="unknown"),
        lambda r: r["checks"][0].pop("evidence"),
    ],
)
def test_report_rejects_protocol_violations(mutation):
    artifact = {"x": 1}
    p = policy({"id": "x", "kind": "exists", "path": "/x"})
    report = run_checks(artifact, p)
    mutation(report)
    with pytest.raises(ValueError):
        validate_report(report, artifact, p)


def test_report_binds_entire_policy_and_artifact():
    p = policy({"id": "x", "kind": "exists"})
    artifact = {"x": 1}
    report = run_checks(artifact, p)
    changed = {**p, "version": 2}
    assert policy_digest(p) != policy_digest(changed)
    with pytest.raises(ValueError, match="policy"):
        validate_report(report, artifact, changed)
    with pytest.raises(ValueError, match="artifact"):
        validate_report(report, {"x": 2}, p)


def test_contains_never_executes_or_fetches():
    p = policy(
        {"id": "url", "kind": "contains", "path": "/url", "value": "http://"},
        {"id": "list", "kind": "contains", "path": "/list", "value": 1},
    )
    report = run_checks({"url": "http://127.0.0.1/secrets", "list": [True]}, p)
    assert [c["status"] for c in report["checks"]] == ["pass", "fail"]


EXAMPLES = Path(__file__).parents[1] / "examples" / "verification"


def load(name):
    return json.loads((EXAMPLES / name).read_text())


def test_webhook_examples_accept_reject_and_require_both_modes():
    p = load("webhook_policy.json")
    good = load("webhook_accepted.json")
    bad = load("webhook_rejected.json")
    assert run_checks(good, p)["decision"] == "accept"
    report = run_checks(bad, p)
    assert report["decision"] == "reject"
    assert "2 effects" in str(report)
    good["scenarios"] = good["scenarios"][:1]
    report = run_checks(good, p)
    assert report["decision"] == "reject"
    assert report["checks"][1]["evidence"]["missing_modes"] == ["concurrent"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s["deliveries"].pop(),
        lambda s: s["ledger"][0].update(amount=999),
        lambda s: s["ledger"].append({"event_id": "extra", "amount": 100}),
        lambda s: s["deliveries"][1].update(amount=999),
        lambda s: s["ledger"].clear(),
    ],
)
def test_webhook_invariants(mutate):
    good = load("webhook_accepted.json")
    mutate(good["scenarios"][0])
    assert run_checks(good, load("webhook_policy.json"))["decision"] == "reject"


def test_claim_provenance_does_not_imply_entailment():
    p = load("claims_policy.json")
    artifact = load("claims_accepted.json")
    report = run_checks(artifact, p)
    assert report["decision"] == "accept"
    assert report["checks"][0]["evidence"]["scope"] == "source_provenance_not_entailment"
    artifact["claims"][0]["text"] = "An unsupported conclusion"
    assert run_checks(artifact, p)["decision"] == "accept"  # Requires rubric for semantic truth.
    artifact["claims"][0]["quote"] = "Made up quotation"
    assert run_checks(artifact, p)["decision"] == "reject"


def test_claims_missing_unapproved_duplicate_source_and_pinning():
    p = load("claims_policy.json")
    artifact = load("claims_accepted.json")
    for mode in ("missing", "source", "duplicate"):
        changed = copy.deepcopy(artifact)
        if mode == "missing":
            changed["claims"][0]["id"] = "not-required"
        elif mode == "source":
            changed["claims"][0]["source_id"] = "arbitrary-url"
        else:
            changed["claims"].append(copy.deepcopy(changed["claims"][0]))
        assert run_checks(changed, p)["decision"] == "reject"
    p["checks"][0]["sources"]["launch-brief"]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="SHA256"):
        validate_policy(p)
