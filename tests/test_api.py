"""End-to-end HTTP protocol and money invariants, using a controlled clock."""

from concurrent.futures import ThreadPoolExecutor
import json

import pytest
from fastapi.testclient import TestClient

from agent_market.api import create_app
from agent_market.service import Market


@pytest.fixture
def env(tmp_path):
    clock = [1_800_000_000.0]
    market = Market(tmp_path / "test.db", clock=lambda: clock[0])
    admin = market.bootstrap()
    app = create_app(market=market)
    client = TestClient(app)
    actors = {"admin": admin}

    def req(who, method, path, body=None, status=200, key=None):
        headers = {"Authorization": "Bearer " + actors[who]["api_key"]}
        if key:
            headers["Idempotency-Key"] = key
        r = client.request(method, "/api/" + path, json=body, headers=headers)
        assert r.status_code == status, (r.status_code, r.text)
        return r.json()

    def post(who, path, body=None, **kw):
        return req(who, "POST", path, {} if body is None else body, **kw)

    def get(who, path, **kw):
        return req(who, "GET", path, **kw)

    for name, role in [
        ("buyer", "buyer"),
        ("owner", "owner"),
        ("operator", "operator"),
        ("other", "owner"),
        *[(f"audit{i}", "auditor") for i in range(6)],
    ]:
        actors[name] = post("admin", "actors", {"name": name, "roles": [role]})
    for name in ["buyer", "owner", "operator", "other"]:
        post("admin", "admin/fund", {"actor_id": actors[name]["actor"]["id"], "amount": 10000})
    post("admin", "admin/development", {"amount": 10000})
    agent = post("owner", "agents", {"name": "Specialist", "family": "software", "tools": ["json"]})
    policy = post(
        "admin",
        "policies",
        {
            "name": "Exact answer",
            "operator_id": actors["operator"]["actor"]["id"],
            "fee": 20,
            "operator_fee": 12,
            "bond": 50,
            "review_seconds": 10,
            "checks": [{"id": "answer", "kind": "equals", "path": "/answer", "expected": 42}],
            "admission_reason": "Replayable task-specific exact-answer check.",
        },
    )

    def create(pilot=True, **kwargs):
        return post(
            "admin" if pilot else "buyer",
            "pilots" if pilot else "tasks",
            {
                "title": "Implement answer API",
                "family": "software",
                "tools": ["json"],
                "requirements": ["answer must equal 42"],
                "value": 1000,
                "loss": 100,
                "spending_cap": 200,
                "tolerance": 1000,
                "policy_ids": [policy["id"]],
                "capacity_deposit": 10,
                "bidding_deadline": clock[0] + 10,
                "submission_deadline": clock[0] + 100,
                **kwargs,
            },
        )

    def award(task):
        tid = task["id"]
        buyer = "admin" if task["pilot"] else "buyer"
        post("owner", f"tasks/{tid}/interest", {"agent_id": agent["id"]})
        post(
            "owner",
            f"tasks/{tid}/bids",
            {"agent_id": agent["id"], "offers": [{"policy_id": policy["id"], "price": 100}]},
        )
        clock[0] += 11
        result = post(buyer, f"tasks/{tid}/select")
        if result["state"] == "AWAITING_CONFIRMATION":
            post("owner", f"tasks/{tid}/confirm")
            result = post("operator", f"tasks/{tid}/confirm")
        return result

    def reviewer(tid, kind):
        matches = []
        for name in actors:
            if name.startswith("audit"):
                for job in get(name, "audit-jobs"):
                    if job["task_id"] == tid and job["kind"] == kind:
                        matches.append(name)
        assert len(matches) == 1, (kind, matches)
        return matches[0]

    return locals()


def prepared(e, answer=42):
    task = e["award"](e["create"]())
    tid = task["id"]
    e["post"]("owner", f"tasks/{tid}/submit", {"artifact": {"answer": answer}})
    e["post"]("operator", f"tasks/{tid}/verify")
    reviewer = e["reviewer"](tid, "operational")
    e["post"](reviewer, f"tasks/{tid}/audit/operational")
    return tid


def assert_ledger(market):
    with market.store.read() as c:
        issued = c.execute(
            "SELECT COALESCE(SUM(amount),0) FROM transfers WHERE source='issuance'"
        ).fetchone()[0]
        balance = c.execute("SELECT SUM(balance) FROM accounts").fetchone()[0]
        assert balance == issued
        assert c.execute("SELECT MIN(balance) FROM accounts").fetchone()[0] >= 0


def test_accept_settle_and_independent_label(env):
    e = env
    tid = prepared(e)
    e["clock"][0] += 11
    t = e["post"]("owner", f"tasks/{tid}/settle", key="settlement")
    assert t["state"] == "SETTLED" and t["final_decision"] == "accept"
    assert e["get"]("owner", "wallet")["balance"] == 10100
    assert e["get"]("operator", "wallet")["balance"] == 10012
    summary = e["get"]("owner", f"evidence-summary?agent_id={e['agent']['id']}")
    assert summary["unresolved"] == 1 and summary["labelled"] == 0
    assessor = e["reviewer"](tid, "substantive")
    e["post"](
        assessor,
        f"tasks/{tid}/audit/label",
        {"correct": True, "reason": "Independent exact-answer reference."},
    )
    assert e["get"]("owner", f"evidence-summary?agent_id={e['agent']['id']}")["labelled"] == 1
    e["post"]("owner", f"tasks/{tid}/settle", key="settlement")
    assert e["get"]("owner", "wallet")["balance"] == 10100
    from agent_market.audits import commitment

    assert commitment(t["audit_seed"]) == t["audit_commitment"]
    assert_ledger(e["market"])


def test_rejected_work_still_pays_valid_verification(env):
    e = env
    tid = prepared(e, 0)
    e["post"]("owner", f"tasks/{tid}/appeal", {"reason": "Please independently review rejection."})
    e["clock"][0] += 11
    t = e["post"]("operator", f"tasks/{tid}/settle")
    assert t["final_decision"] == "reject"
    assert e["get"]("owner", "wallet")["balance"] == 10000
    assert e["get"]("operator", "wallet")["balance"] == 10012
    assert_ledger(e["market"])


def test_expired_buyer_challenge_does_not_erase_acceptance(env):
    e = env
    tid = prepared(e)
    e["post"](
        "admin",
        f"tasks/{tid}/challenge",
        {"reason": "Buyer requests an investigation.", "evidence": {"claim": "unexpected behavior"}},
    )
    e["clock"][0] += 11
    assert e["post"]("owner", f"tasks/{tid}/settle")["final_decision"] == "accept"


def test_no_delivery_and_operator_timeout_release_funds(env):
    e = env
    for delivered in [False, True]:
        t = e["award"](e["create"]())
        tid = t["id"]
        if delivered:
            e["post"]("owner", f"tasks/{tid}/submit", {"artifact": {"answer": 42}})
        e["clock"][0] += 200
        t = e["post"]("admin", f"tasks/{tid}/expire")
        assert t["state"] == ("VERIFICATION_FAILED" if delivered else "NON_DELIVERY")
    assert e["get"]("operator", "wallet")["balance"] == 10000
    assert e["get"]("owner", "wallet")["balance"] == 10000
    assert_ledger(e["market"])


def test_missing_auditor_has_bounded_refund(env):
    e = env
    t = e["award"](e["create"]())
    tid = t["id"]
    e["post"]("owner", f"tasks/{tid}/submit", {"artifact": {"answer": 42}})
    e["post"]("operator", f"tasks/{tid}/verify")
    e["clock"][0] += 100
    assert e["post"]("owner", f"tasks/{tid}/expire")["state"] == "VERIFICATION_FAILED"
    assert_ledger(e["market"])


def test_no_cold_start_production_award_and_no_unauthorized_pilot(env):
    e = env
    t = e["award"](e["create"](pilot=False))
    assert t["state"] == "NO_AWARD"
    assert e["get"]("owner", "wallet")["balance"] == 10000
    body = {
        k: v
        for k, v in e["create"]().items()
        if k in __import__("agent_market.models", fromlist=["TaskInput"]).TaskInput.model_fields
    }
    body["bidding_deadline"] = e["clock"][0] + 10
    body["submission_deadline"] = e["clock"][0] + 100
    e["post"]("buyer", "pilots", body, status=403)


def test_production_supported_evidence(env):
    e = env
    records = [
        {
            "task_id": f"history{i}",
            "agent_id": e["agent"]["id"],
            "policy_id": e["policy"]["id"],
            "family": "software",
            "difficulty": "standard",
            "configuration": "v1",
            "price": 100,
            "delivered": True,
            "accepted": i < 200,
            "correct": i < 200,
            "audit_sampled": True,
            "source": "production",
        }
        for i in range(220)
    ]
    e["post"](
        "admin",
        "evidence/import",
        {"provenance": "Synthetic fixture: independently labelled outcomes.", "records": records},
    )
    assert e["award"](e["create"](pilot=False))["state"] == "AWARDED"


def test_sealed_bids_buyer_terms_and_private_artifact(env):
    e = env
    t = e["create"]()
    tid = t["id"]
    e["post"](
        "owner",
        f"tasks/{tid}/bids",
        {"agent_id": e["agent"]["id"], "offers": [{"policy_id": e["policy"]["id"], "price": 100}]},
    )
    assert e["get"]("other", f"tasks/{tid}/bids") == []
    assert "value" not in e["get"]("owner", f"tasks/{tid}")
    e["clock"][0] += 11
    e["post"]("admin", f"tasks/{tid}/select")
    v = e["get"]("owner", f"tasks/{tid}")
    assert "score" not in v["selected"] and "reserve" not in v["selected"]
    assert "audit_seed" not in v and "substantive_sampled" not in v
    e["post"]("owner", f"tasks/{tid}/confirm")
    e["post"]("operator", f"tasks/{tid}/confirm")
    e["post"]("owner", f"tasks/{tid}/submit", {"artifact": {"answer": 42, "secret": "private_context"}})
    e["get"]("other", f"tasks/{tid}/artifact", status=403)
    e["post"]("operator", f"tasks/{tid}/verify")
    jobs = {name: e["get"](name, "audit-jobs") for name in e["actors"] if name.startswith("audit")}
    op = e["reviewer"](tid, "operational")
    unrelated = next(name for name, js in jobs.items() if not js)
    e["post"](unrelated, f"tasks/{tid}/audit/operational", status=403)
    e["post"]("operator", f"tasks/{tid}/audit/operational", status=403)
    e["post"](op, f"tasks/{tid}/audit/operational")


def test_http_auth_validation_idempotency_and_key_at_rest(env):
    e = env
    c = e["client"]
    assert c.get("/api/tasks").status_code == 401
    assert c.get("/api/me", headers={"Authorization": "Bearer bad"}).status_code == 401
    assert c.get("/openapi.json").status_code == 200
    assert c.get("/").status_code == 200
    assert c.get("/").headers["content-security-policy"]
    data = {"actor_id": e["actors"]["buyer"]["actor"]["id"], "amount": 50}
    first = e["post"]("admin", "admin/fund", data, key="topup")
    assert first == e["post"]("admin", "admin/fund", data, key="topup")
    e["post"]("admin", "admin/fund", {**data, "amount": 51}, key="topup", status=409)
    e["post"]("owner", "admin/fund", data, status=403)
    actor = e["post"]("admin", "actors", {"name": "Temporary", "roles": ["owner"]}, key="account")
    second = e["post"]("admin", "actors", {"name": "Temporary", "roles": ["owner"]}, key="account")
    assert "api_key" not in second
    with e["market"].store.read() as db:
        assert actor["api_key"] not in json.dumps([dict(r) for r in db.execute("SELECT * FROM idempotency")])
    r = c.post("/api/tasks", content=b"x" * (2 * 1024 * 1024 + 1))
    assert r.status_code == 413


def test_concurrent_settlement_pays_once(env):
    e = env
    tid = prepared(e)
    e["clock"][0] += 11
    actor = e["actors"]["owner"]["actor"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: e["market"].command(actor, "settle", {}, tid), range(16)))
    assert all(r["state"] == "SETTLED" for r in results)
    assert e["get"]("owner", "wallet")["balance"] == 10100
    assert_ledger(e["market"])
