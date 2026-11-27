"""Security regression tests over real transactions, role bindings and deadlines."""

import copy
import sqlite3

import pytest

from agent_market.db import MAX_CREDITS, Conflict, Forbidden, Store
from agent_market.models import AgentInput, PolicyInput, TaskInput
from agent_market.service import Market
from agent_market.verification import run_checks


@pytest.fixture
def system(tmp_path):
    now = [1000.0]
    market = Market(str(tmp_path / "market.db"), clock=lambda: now[0])
    admin = market.bootstrap()["actor"]
    actors = {"admin": admin}
    for role in ["owner", "operator", "buyer"]:
        actors[role] = market.command(admin, "create_actor", {"name": role, "roles": [role]})["actor"]
    actors["auditors"] = [
        market.command(admin, "create_actor", {"name": f"auditor-{i}", "roles": ["auditor"]})["actor"]
        for i in range(6)
    ]
    for role in ["owner", "operator", "buyer"]:
        market.command(admin, "fund", {"actor_id": actors[role]["id"], "amount": 10000})
    market.command(admin, "development", {"amount": 10000})
    agent = market.command(actors["owner"], "agent", AgentInput(name="Worker", family="repair").model_dump())
    return market, now, actors, agent


def begin(system, *, checks=None, rubric=None, verify=True, artifact=None, audit_rate=1, substantive_rate=1):
    market, now, actors, agent = system
    p = market.command(
        actors["admin"],
        "policy",
        PolicyInput(
            name="Security policy",
            operator_id=actors["operator"]["id"],
            fee=20,
            operator_fee=10,
            bond=50,
            review_seconds=10,
            audit_rate=audit_rate,
            substantive_rate=substantive_rate,
            checks=checks or [{"id": "answer", "kind": "equals", "path": "/answer", "expected": 42}],
            rubric=rubric or [],
            admission_reason="Controlled regression verification policy.",
        ).model_dump(),
    )
    task = market.command(
        actors["admin"],
        "task",
        TaskInput(
            title="Fix webhook",
            family="repair",
            requirements=["Exactly one effect"],
            value=1000,
            loss=300,
            spending_cap=200,
            policy_ids=[p["id"]],
            bidding_deadline=now[0] + 10,
            submission_deadline=now[0] + 100,
            pilot=True,
        ).model_dump(),
    )
    tid = task["id"]
    market.command(
        actors["owner"],
        "bid",
        {"agent_id": agent["id"], "offers": [{"policy_id": p["id"], "price": 100}]},
        tid,
    )
    now[0] += 11
    market.command(actors["admin"], "select", {}, tid)
    market.command(actors["owner"], "confirm", {}, tid)
    market.command(actors["operator"], "confirm", {}, tid)
    market.command(actors["owner"], "submit", {"artifact": artifact or {"answer": 42}}, tid)
    if verify:
        market.command(actors["operator"], "verify", {}, tid)
    return tid, p


def stored(system, tid):
    with system[0].store.read() as connection:
        return system[0].store.get(connection, "task", tid)


def assigned(system, tid, kind):
    identifier = stored(system, tid)["auditor_assignments"][kind]
    return next(actor for actor in system[2]["auditors"] if actor["id"] == identifier)


def test_actor_idempotency_never_persists_plaintext_api_key(system):
    market, _, actors, _ = system
    body = {"name": "once", "roles": ["buyer"]}
    created = market.command(actors["admin"], "create_actor", body, key="create-once")
    retry = market.command(actors["admin"], "create_actor", body, key="create-once")
    assert created["actor"] == retry["actor"]
    assert "api_key" not in retry and retry["key_already_returned"]
    with market.store.read() as connection:
        results = str([tuple(row) for row in connection.execute("SELECT * FROM idempotency")])
        assert created["api_key"] not in results


def test_read_connections_close_and_credits_do_not_overflow(system):
    market, now, actors, _ = system
    with market.store.read() as connection:
        connection.execute("SELECT 1")
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")
    with market.store.transaction() as connection:
        Store.transfer(connection, "max", "issuance", "overflow-test", MAX_CREDITS, "test", None, now[0])
    with pytest.raises(Conflict, match="integer credit"):
        with market.store.transaction() as connection:
            Store.transfer(connection, "extra", "issuance", "overflow-test", 1, "test", None, now[0])
    with market.store.read() as connection:
        assert Store.balance(connection, "overflow-test") == MAX_CREDITS


def test_assigned_only_access_and_private_terms_stay_private(system):
    market, _, actors, _ = system
    tid, _ = begin(system, rubric=["Quality"])
    t = stored(system, tid)
    assert len(set(t["auditor_assignments"].values())) == 5
    owner_view = market.query(actors["owner"], "task", tid)
    assert "score" not in owner_view["selected"] and "reserve" not in owner_view["selected"]
    assert "substantive_sampled" not in owner_view
    assert "substantive" not in owner_view["auditor_assignments"]
    outsider = next(a for a in actors["auditors"] if a["id"] not in t["auditor_assignments"].values())
    assert market.query(outsider, "audit_jobs") == []
    with pytest.raises(Forbidden):
        market.command(outsider, "operational", {}, tid)
    assert market.query(assigned(system, tid, "substantive"), "audit_jobs") == []
    jobs = market.query(assigned(system, tid, "operational"), "audit_jobs")
    assert jobs[0]["artifact"] == {"answer": 42}


def test_supplier_can_settle_and_pending_sample_remains_visible_to_estimator(system):
    market, now, actors, _ = system
    tid, _ = begin(system)
    market.command(assigned(system, tid, "operational"), "operational", {}, tid)
    with pytest.raises(Conflict):
        market.command(actors["owner"], "settle", {}, tid)
    now[0] += 11
    task = market.command(actors["owner"], "settle", {}, tid)
    assert task["state"] == "SETTLED" and task["final_decision"] == "accept"
    with market.store.read() as connection:
        evidence = market.store.get(connection, "evidence", tid)
        assert evidence["audit_sampled"] is True and evidence["correct"] is None
    substantive = assigned(system, tid, "substantive")
    assert market.query(substantive, "audit_jobs")[0]["kind"] == "substantive"
    with pytest.raises(Forbidden):
        market.command(assigned(system, tid, "operational"), "label", {"correct": True}, tid)
    market.command(substantive, "label", {"correct": True}, tid)


def test_missing_operator_report_has_bounded_refund_without_false_nondelivery(system):
    market, now, actors, _ = system
    tid, _ = begin(system, verify=False)
    now[0] += 11
    with pytest.raises(Conflict, match="deadline"):
        market.command(actors["operator"], "verify", {}, tid)
    task = market.command(actors["owner"], "expire", {}, tid)
    assert task["state"] == "VERIFICATION_FAILED"
    with market.store.read() as connection:
        assert Store.balance(connection, "development") == 10000
        assert Store.balance(connection, actors["operator"]["id"]) == 10000
        evidence = market.store.get(connection, "evidence", tid)
        assert evidence["delivered"] is True and evidence["accepted"] is None
        assert evidence["audit_sampled"] is False


def test_external_audit_uncertainty_expires_without_fraud_or_fee(system):
    market, now, actors, _ = system
    tid, _ = begin(system, checks=[{"id": "external", "kind": "external"}])
    market.command(assigned(system, tid, "operational"), "operational", {}, tid)
    assert stored(system, tid)["operational_audit"]["status"] == "inconclusive"
    now[0] += 21
    task = market.command(actors["operator"], "expire", {}, tid)
    assert task["state"] == "VERIFICATION_FAILED"
    assert not task.get("fraud")
    with market.store.read() as connection:
        assert Store.balance(connection, actors["operator"]["id"]) == 10000


def test_external_execution_can_be_resolved_by_assigned_fresh_adjudicator(system):
    market, now, actors, _ = system
    tid, _ = begin(system, checks=[{"id": "external", "kind": "external"}])
    market.command(assigned(system, tid, "operational"), "operational", {}, tid)
    market.command(
        assigned(system, tid, "adjudication"),
        "adjudicate",
        {
            "decision": "accept",
            "reason": "Inspected independent signed execution transcript.",
            "operational_valid": True,
            "operational_evidence": {"execution_id": "independent-123"},
        },
        tid,
    )
    now[0] += 11
    task = market.command(actors["owner"], "settle", {}, tid)
    assert task["state"] == "SETTLED" and task["final_decision"] == "accept"
    assert task["operational_audit"]["status"] == "passed"


def test_late_forgery_detection_preserves_executor_appeal_window(system):
    market, now, actors, _ = system
    tid, policy = begin(system, artifact={"answer": 0}, verify=False)
    report = run_checks({"answer": 0}, policy)
    report["checks"][0]["status"] = "pass"
    report["decision"] = "accept"
    market.command(actors["operator"], "verify", {"report": report}, tid)
    now[0] += 11
    market.command(assigned(system, tid, "operational"), "operational", {}, tid)
    task = stored(system, tid)
    assert task["decision"] == "reject" and task["review_deadline"] > now[0]
    market.command(
        actors["owner"], "appeal", {"reason": "Request independent review of the diagnostics."}, tid
    )


def test_forged_rejection_correction_can_use_subsequent_rubric(system):
    market, _, actors, _ = system
    tid, policy = begin(system, rubric=["Quality"], verify=False)
    report = run_checks({"answer": 42}, policy)
    report["checks"][0]["status"] = "fail"
    report["decision"] = "reject"
    market.command(actors["operator"], "verify", {"report": report}, tid)
    market.command(assigned(system, tid, "operational"), "operational", {}, tid)
    for kind in ["rubric_0", "rubric_1"]:
        market.command(assigned(system, tid, kind), "review", {"scores": [4]}, tid)
    assert stored(system, tid)["decision"] == "accept"


def test_recovery_requires_confirmed_finding_and_cannot_exceed_original_payment(system):
    market, now, actors, _ = system
    tid, _ = begin(system)
    market.command(assigned(system, tid, "operational"), "operational", {}, tid)
    now[0] += 11
    market.command(actors["owner"], "settle", {}, tid)
    market.command(assigned(system, tid, "substantive"), "label", {"correct": False}, tid)
    recovery = {
        "task_id": tid,
        "source": actors["owner"]["id"],
        "target": "development",
        "amount": 60,
        "reason": "Confirmed delivery evidence fabrication.",
    }
    with pytest.raises(Conflict, match="confirmed fraud"):
        market.command(actors["admin"], "recover", recovery)
    market.command(
        actors["admin"],
        "confirm_fraud",
        {
            "task_id": tid,
            "source": actors["owner"]["id"],
            "reason": "Confirmed fabricated execution evidence.",
            "evidence": {"finding": "independent investigation report", "id": "case-7"},
        },
    )
    market.command(actors["admin"], "recover", recovery)
    with pytest.raises(Conflict, match="remaining original"):
        market.command(actors["admin"], "recover", recovery)
    remaining = copy.deepcopy(recovery)
    remaining["amount"] = 40
    market.command(actors["admin"], "recover", remaining)
    assert stored(system, tid)["final_decision"] == "accept"  # Original ledger decision is immutable.


def test_adjudicator_cannot_skip_required_rubric_reviews(system):
    market, _, _, _ = system
    tid, _ = begin(system, rubric=["Quality"])
    with pytest.raises(Conflict, match="two independent rubric"):
        market.command(
            assigned(system, tid, "adjudication"),
            "adjudicate",
            {"decision": "accept", "reason": "Attempt to accept without collecting required reviews."},
            tid,
        )


def test_exact_and_half_open_integer_price_support(system, monkeypatch):
    from agent_market import evidence

    market, _, _, agent = system
    monkeypatch.setattr(evidence, "estimate_evidence", lambda records, **kwargs: kwargs)
    task = {"family": "repair", "difficulty": "standard"}
    with market.store.read() as connection:
        assert market._estimate(connection, task, agent, {"id": "p", "price_bands": []}, 99)[
            "price_band"
        ] == [99, 99]
        assert market._estimate(connection, task, agent, {"id": "p", "price_bands": [[0, 100]]}, 99)[
            "price_band"
        ] == [0, 99]
        assert (
            market._estimate(connection, task, agent, {"id": "p", "price_bands": [[0, 100]]}, 100)[
                "supported"
            ]
            is False
        )


def test_admin_can_fill_an_assignment_with_a_fresh_provisioned_reviewer(system):
    market, _, actors, _ = system
    tid, _ = begin(system)
    original = assigned(system, tid, "operational")
    used = set(stored(system, tid)["auditor_assignments"].values())
    replacement = next(actor for actor in actors["auditors"] if actor["id"] not in used)
    market.command(
        actors["admin"],
        "reassign_auditor",
        {
            "task_id": tid,
            "kind": "operational",
            "auditor_id": replacement["id"],
            "reason": "Original assigned reviewer unavailable.",
        },
    )
    with pytest.raises(Forbidden):
        market.command(original, "operational", {}, tid)
    market.command(replacement, "operational", {}, tid)


def test_key_rotation_revokes_old_key_and_returns_replacement_only_once(system):
    market, _, actors, _ = system
    created = market.command(actors["admin"], "create_actor", {"name": "rotator", "roles": ["owner"]})
    original_key = created["api_key"]
    authenticated = market.authenticate(original_key)
    rotated = market.command(authenticated, "rotate_key", {}, key="rotate-once")
    assert rotated["api_key"] != original_key
    with pytest.raises(Forbidden):
        market.authenticate(original_key)
    fresh = market.authenticate(rotated["api_key"])
    assert fresh["id"] == authenticated["id"]
    retry = market.command(fresh, "rotate_key", {}, key="rotate-once")
    assert "api_key" not in retry and retry["key_already_returned"] is True
    assert market.authenticate(rotated["api_key"])["id"] == fresh["id"]
    with market.store.read() as connection:
        cached = str([tuple(row) for row in connection.execute("SELECT * FROM idempotency")])
        assert original_key not in cached and rotated["api_key"] not in cached


def test_only_admin_can_rotate_another_account_and_roles_are_not_client_controlled(system):
    market, _, actors, _ = system
    owner = actors["owner"]
    with pytest.raises(Forbidden):
        market.command(owner, "rotate_key", {"actor_id": actors["operator"]["id"]})
    forged = {**owner, "roles": ["admin"]}
    with pytest.raises(Forbidden):
        market.command(forged, "rotate_key", {"actor_id": actors["operator"]["id"]})
    rotated = market.command(actors["admin"], "rotate_key", {"actor_id": owner["id"]})
    assert market.authenticate(rotated["api_key"])["id"] == owner["id"]


def test_deactivated_account_rejected_even_with_stale_actor_and_cached_result(system):
    market, _, actors, _ = system
    created = market.command(actors["admin"], "create_actor", {"name": "deactivated", "roles": ["owner"]})
    stale = market.authenticate(created["api_key"])
    rotated = market.command(stale, "rotate_key", {}, key="previous-command")
    result = market.command(
        actors["admin"],
        "deactivate_actor",
        {"actor_id": stale["id"], "reason": "Account owner requested access revocation."},
    )
    assert result["active"] is False
    with pytest.raises(Forbidden):
        market.authenticate(created["api_key"])
    with pytest.raises(Forbidden):
        market.authenticate(rotated["api_key"])
    with pytest.raises(Forbidden, match="disabled"):
        market.command(stale, "rotate_key", {}, key="previous-command")
    listing = market.query(actors["admin"], "actors")
    assert next(account for account in listing if account["id"] == stale["id"])["active"] is False
    with pytest.raises(Forbidden):
        market.command(
            actors["owner"],
            "deactivate_actor",
            {"actor_id": actors["operator"]["id"], "reason": "Unauthorized revocation."},
        )


def test_last_admin_and_self_deactivation_protected(system):
    market, _, actors, _ = system
    admin = actors["admin"]
    body = {"actor_id": admin["id"], "reason": "Attempt administrator deactivation."}
    with pytest.raises(Conflict, match="last active administrator"):
        market.command(admin, "deactivate_actor", body)
    second = market.command(admin, "create_actor", {"name": "Second admin", "roles": ["admin"]})["actor"]
    with pytest.raises(Conflict, match="own account"):
        market.command(admin, "deactivate_actor", body)
    market.command(second, "deactivate_actor", body)
    with pytest.raises(Forbidden):
        market.command(admin, "create_actor", {"name": "revoked", "roles": ["buyer"]})


def test_pilots_force_both_audits_when_base_policy_rates_are_zero(system):
    tid, _ = begin(system, verify=False, audit_rate=0, substantive_rate=0)
    result = stored(system, tid)
    assert result["operational_sampled"] is True
    assert result["substantive_sampled"] is True
