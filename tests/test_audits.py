import copy

import pytest

from agent_market.audits import audit_report, commitment, sample
from agent_market.verification import run_checks


POLICY = {"checks": [{"id": "answer", "kind": "equals", "path": "/answer", "expected": 42}]}


@pytest.mark.parametrize("artifact", [{"answer": 42}, {"answer": 41}])
def test_honest_acceptance_and_rejection_are_valid(artifact):
    report = run_checks(artifact, POLICY)
    audit = audit_report(artifact, POLICY, report)
    assert audit["valid"] is True
    assert audit["status"] == "valid"
    assert audit["reasons"] == []


def test_independent_replay_detects_forged_pass_and_evidence():
    artifact = {"answer": 0}
    report = run_checks(artifact, POLICY)
    report["checks"][0].update(status="pass", evidence={"path": "/answer", "matched": True})
    report["decision"] = "accept"
    audit = audit_report(artifact, POLICY, report)
    assert audit["valid"] is False
    assert len(audit["reasons"]) == 2
    assert audit["replay"]["decision"] == "reject"


def test_audit_rejects_omitted_checks_and_wrong_artifact():
    artifact = {"answer": 42}
    report = run_checks(artifact, POLICY)
    assert audit_report({"answer": 0}, POLICY, report)["valid"] is False
    report["checks"] = []
    assert audit_report(artifact, POLICY, report)["valid"] is False


def test_matching_outcomes_but_fabricated_evidence_are_invalid():
    artifact = {"answer": 42}
    report = run_checks(artifact, POLICY)
    report["checks"][0]["evidence"]["imaginary_execution"] = True
    assert audit_report(artifact, POLICY, report)["valid"] is False


def test_evidence_boolean_cannot_be_replaced_with_numeric_one():
    artifact = {"answer": 42}
    report = run_checks(artifact, POLICY)
    report["checks"][0]["evidence"]["matched"] = 1
    assert audit_report(artifact, POLICY, report)["valid"] is False


def test_nonreplayable_outcome_is_unresolved_not_fraud():
    p = {"checks": [{"id": "remote", "kind": "external", "description": "Pinned independent runner"}]}
    report = run_checks({}, p)
    assert audit_report({}, p, report)["valid"] is None
    report["checks"][0].update(status="pass", evidence={"execution_id": "offsite-run-123"})
    report["decision"] = "accept"
    audit = audit_report({}, p, report)
    assert audit["valid"] is None
    assert audit["status"] == "inconclusive"


def test_established_misreport_overrides_external_uncertainty():
    p = copy.deepcopy(POLICY)
    p["checks"].append({"id": "remote", "kind": "external"})
    report = run_checks({"answer": 0}, p)
    report["checks"][0].update(status="pass")
    report["decision"] = "inconclusive"
    assert audit_report({"answer": 0}, p, report)["valid"] is False


def test_commitments_reproducible_and_seed_sensitive():
    assert len(commitment("seed-one")) == 64
    assert commitment("seed-one") == commitment("seed-one")
    assert commitment("seed-one") != commitment("seed-two")


def test_sampling_deterministic_boundaries_and_domain_separation():
    sequence = [sample("secret", str(i), "operational", 0.25) for i in range(2000)]
    assert sequence == [sample("secret", str(i), "operational", 0.25) for i in range(2000)]
    second = [sample("secret", str(i), "substantive", 0.25) for i in range(2000)]
    assert sequence != second
    assert 400 < sum(sequence) < 600
    assert all(not sample("secret", str(i), "operational", 0) for i in range(50))
    assert all(sample("secret", str(i), "operational", 1) for i in range(50))


@pytest.mark.parametrize("rate", [-0.01, 1.01, float("nan"), float("inf"), True, "0.5", 10**400])
def test_sampling_rejects_bad_rates(rate):
    with pytest.raises(ValueError):
        sample("seed", "task", "operational", rate)


@pytest.mark.parametrize("seed", ["", 1, None, "\ud800"])
def test_commitment_rejects_bad_seed(seed):
    with pytest.raises(ValueError):
        commitment(seed)
