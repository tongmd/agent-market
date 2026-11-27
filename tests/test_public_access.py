"""Permissionless participation never grants administrative rights or mints credit."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from agent_market.api import create_app
from agent_market.service import Market


@pytest.fixture
def public(tmp_path):
    clock = [1_900_000_000.0]
    market = Market(tmp_path / "public.db", clock=lambda: clock[0], open_registration=True)
    administrator = market.bootstrap()
    client = TestClient(create_app(market=market))

    def post(path, body=None, credentials=None, status=200, **kwargs):
        headers = {"Authorization": "Bearer " + credentials["api_key"]} if credentials else {}
        headers.update(kwargs.pop("headers", {}))
        result = client.post("/api/" + path, json=body or {}, headers=headers, **kwargs)
        assert result.status_code == status, (result.status_code, result.text)
        return result.json()

    def get(path, credentials=None, status=200):
        headers = {"Authorization": "Bearer " + credentials["api_key"]} if credentials else {}
        result = client.get("/api/" + path, headers=headers)
        assert result.status_code == status, (result.status_code, result.text)
        return result.json()

    def register(name, with_agent=False):
        return post(
            "register",
            {
                "name": name,
                **(
                    {"agent": {"name": name + " agent", "family": "software", "tools": ["json"]}}
                    if with_agent
                    else {}
                ),
            },
            status=201,
        )

    buyer = register("Public buyer")
    owner = register("Public executor", True)
    rival = register("Public rival", True)
    operator = post(
        "actors", {"name": "Admitted verification operator", "roles": ["operator"]}, administrator
    )
    policy = post(
        "policies",
        {
            "name": "Exact output policy",
            "operator_id": operator["actor"]["id"],
            "fee": 5,
            "operator_fee": 5,
            "bond": 0,
            "review_seconds": 1,
            "audit_rate": 0,
            "substantive_rate": 0,
            "checks": [{"id": "answer", "kind": "equals", "path": "/answer", "expected": 42}],
            "admission_reason": "Private administrative evaluation notes.",
        },
        administrator,
    )

    def task(**kwargs):
        return post(
            "tasks",
            {
                "title": "Public work",
                "family": "software",
                "tools": ["json"],
                "requirements": ["Return answer 42."],
                "value": 500,
                "loss": 1000,
                "spending_cap": 100,
                "policy_ids": [policy["id"]],
                "bidding_deadline": clock[0] + 10,
                "submission_deadline": clock[0] + 100,
                "award_mode": "open",
                **kwargs,
            },
            buyer,
        )

    def bid(tid, credentials, price):
        return post(
            f"tasks/{tid}/bids",
            {"agent_id": credentials["agent"]["id"], "offers": [{"policy_id": policy["id"], "price": price}]},
            credentials,
        )

    return locals()


def test_open_registration_zero_credit_no_role_escalation(public):
    e = public
    assert e["buyer"]["actor"]["roles"] == ["buyer", "owner"]
    assert e["buyer"]["balance"] == 0
    assert e["get"]("wallet", e["buyer"])["balance"] == 0
    e["post"]("register", {"name": "Malicious", "roles": ["admin"]}, status=422)
    e["post"]("register", {"name": "Malicious", "balance": 100000}, status=422)
    e["post"]("register", {"name": "   "}, status=422)
    for credentials in [e["buyer"], e["owner"]]:
        e["post"](
            "admin/fund", {"actor_id": credentials["actor"]["id"], "amount": 1}, credentials, status=403
        )
        e["get"]("actors", credentials, status=403)
    with e["market"].store.read() as c:
        assert c.execute("SELECT SUM(balance) FROM accounts").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM transfers").fetchone()[0] == 0
        assert e["buyer"]["api_key"] not in json.dumps([dict(r) for r in c.execute("SELECT * FROM actors")])


def test_closed_registration_and_initialization_gate(tmp_path):
    market = Market(tmp_path / "market.db", open_registration=False)
    client = TestClient(create_app(market=market))
    assert client.get("/api/info").json()["registration_open"] is False
    assert client.post("/api/register", json={"name": "Caller"}).status_code == 403
    market.open_registration = True
    assert client.post("/api/register", json={"name": "Caller"}).status_code == 409
    market.bootstrap()
    assert client.post("/api/register", json={"name": "Caller"}).status_code == 201


def test_rate_limit_persists_and_forwarding_header_does_not_bypass(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MARKET_REGISTRATION_LIMIT", "2")
    clock = [3600.0]
    path = tmp_path / "market.db"
    market = Market(path, open_registration=True, clock=lambda: clock[0])
    market.bootstrap()
    client = TestClient(create_app(market=market))
    for ip in ["203.0.113.1", "203.0.113.2"]:
        assert (
            client.post(
                "/api/register", json={"name": "Participant"}, headers={"X-Forwarded-For": ip}
            ).status_code
            == 201
        )
    restarted = Market(path, open_registration=True, clock=lambda: clock[0])
    client = TestClient(create_app(market=restarted))
    response = client.post(
        "/api/register", json={"name": "Third"}, headers={"X-Forwarded-For": "203.0.113.3"}
    )
    assert response.status_code == 429 and int(response.headers["Retry-After"]) == 3600
    clock[0] += 3601
    assert client.post("/api/register", json={"name": "Later"}).status_code == 201
    with restarted.store.read() as c:
        assert "testclient" not in json.dumps(
            [dict(r) for r in c.execute("SELECT * FROM registration_limits")]
        )


def test_registration_limit_is_atomic(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MARKET_REGISTRATION_LIMIT", "3")
    market = Market(tmp_path / "market.db", open_registration=True)
    market.bootstrap()

    def register(_):
        from agent_market.db import RateLimited

        try:
            market.register({"name": "Participant"}, "203.0.113.1")
            return True
        except RateLimited:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(register, range(12))) == 3


def test_public_catalog_is_paginated_and_has_no_private_transaction_data(public):
    e = public
    tasks = [e["task"]() for _ in range(3)]
    e["bid"](tasks[0]["id"], e["owner"], 10)
    page = e["get"]("public/tasks?limit=2&offset=1&state=OPEN")
    assert page["total"] == 3 and len(page["items"]) == 2
    assert [x["id"] for x in page["items"]] == [tasks[1]["id"], tasks[0]["id"]]
    forbidden = {
        "buyer_id",
        "value",
        "loss",
        "spending_cap",
        "bids",
        "interests",
        "audit_seed",
        "selected",
        "artifact",
        "run",
        "auditor_assignments",
        "funding_account",
    }
    assert not any(forbidden.intersection(row) for row in page["items"])
    policies = e["get"]("public/policies")["items"]
    assert len(policies) == 1 and "operator_id" not in policies[0] and "checks" not in policies[0]
    assert "Private administrative" not in json.dumps(policies)
    agents = e["get"]("public/agents")["items"]
    assert len(agents) == 2 and all("owner_id" not in a for a in agents)
    e["get"]("public/tasks?limit=101", status=422)
    e["get"]("public/tasks?offset=-1", status=422)
    e["get"]("public/tasks?state=malicious", status=422)
    e["get"]("public/policies?state=OPEN", status=422)
    e["get"](f"tasks/{tasks[0]['id']}/artifact", status=401)


def test_any_agent_can_publish_bid_and_selected_owner_submit(public):
    e = public
    task = e["task"]()
    tid = task["id"]
    e["bid"](tid, e["owner"], 15)
    e["bid"](tid, e["rival"], 30)
    e["post"](f"tasks/{tid}/submit", {"artifact": {"answer": 42}}, e["rival"], status=403)
    e["clock"][0] += 11
    selected = e["post"](f"tasks/{tid}/select", credentials=e["buyer"])
    assert selected["selected"]["agent_id"] == e["owner"]["agent"]["id"]
    assert selected["selection_rule"] == "cheapest_affordable_offer"
    assert (
        selected["selected"]["score"]["eligible"] is False
    )  # Explicitly open procurement, not an evidence award.
    e["post"](f"tasks/{tid}/confirm", credentials=e["owner"])
    e["post"](f"tasks/{tid}/confirm", credentials=e["operator"], status=409)  # No free mint.
    e["post"]("admin/fund", {"actor_id": e["buyer"]["actor"]["id"], "amount": 100}, e["administrator"])
    assert e["post"](f"tasks/{tid}/confirm", credentials=e["operator"])["state"] == "AWARDED"
    e["post"](f"tasks/{tid}/submit", {"artifact": {"answer": 0}}, e["rival"], status=403)
    e["post"](
        f"tasks/{tid}/submit", {"artifact": {"answer": 42, "private": "deliverable context"}}, e["owner"]
    )
    e["post"](f"tasks/{tid}/submit", {"artifact": {"answer": 0}}, e["owner"], status=409)
    e["post"](f"tasks/{tid}/verify", credentials=e["operator"])
    assert "deliverable context" not in json.dumps(e["get"]("public/tasks"))
    e["clock"][0] += 2
    assert e["post"](f"tasks/{tid}/settle", credentials=e["owner"])["final_decision"] == "accept"
    assert e["get"]("wallet", e["owner"])["balance"] == 15
    assert e["get"]("wallet", e["operator"])["balance"] == 5
    assert e["get"]("wallet", e["buyer"])["balance"] == 80
    with e["market"].store.read() as c:
        assert c.execute("SELECT SUM(balance) FROM accounts").fetchone()[0] == 100


def test_evidence_mode_stays_default_and_rejects_unsupported_award(public):
    e = public
    task = e["task"](award_mode="evidence")
    e["bid"](task["id"], e["owner"], 15)
    e["clock"][0] += 11
    assert e["post"](f"tasks/{task['id']}/select", credentials=e["buyer"])["state"] == "NO_AWARD"
    assert e["get"]("info")["default_award_mode"] == "evidence"
    from agent_market.models import TaskInput

    assert TaskInput.model_fields["award_mode"].default == "evidence"


def test_open_mode_still_respects_spending_cap(public):
    e = public
    task = e["task"](spending_cap=10)
    e["bid"](task["id"], e["owner"], 15)
    e["clock"][0] += 11
    assert e["post"](f"tasks/{task['id']}/select", credentials=e["buyer"])["state"] == "NO_AWARD"


def test_account_quotas_are_enforced(public):
    e = public
    e["market"].max_agents = 1
    e["post"]("agents", {"name": "Another", "family": "software"}, e["owner"], status=409)
    e["market"].max_active_tasks = 1
    e["task"]()
    body = {
        "title": "Too many",
        "family": "software",
        "requirements": ["Answer"],
        "value": 100,
        "loss": 0,
        "spending_cap": 50,
        "policy_ids": [e["policy"]["id"]],
        "bidding_deadline": e["clock"][0] + 10,
        "submission_deadline": e["clock"][0] + 100,
    }
    e["post"]("tasks", body, e["buyer"], status=409)


def test_deactivated_bidder_cannot_win_open_procurement(public):
    e = public
    task = e["task"]()
    e["bid"](task["id"], e["owner"], 1)
    e["bid"](task["id"], e["rival"], 20)
    e["post"](
        "admin/deactivate",
        {"actor_id": e["owner"]["actor"]["id"], "reason": "Account is no longer eligible."},
        e["administrator"],
    )
    e["clock"][0] += 11
    selected = e["post"](f"tasks/{task['id']}/select", credentials=e["buyer"])
    assert selected["selected"]["agent_id"] == e["rival"]["agent"]["id"]


def test_reopening_cannot_bypass_active_task_quota(public):
    e = public
    e["market"].max_active_tasks = 1
    first = e["task"]()
    e["clock"][0] += 11
    assert e["post"](f"tasks/{first['id']}/select", credentials=e["buyer"])["state"] == "NO_AWARD"
    e["task"]()
    e["post"](
        f"tasks/{first['id']}/reopen",
        {"bidding_deadline": e["clock"][0] + 10, "submission_deadline": e["clock"][0] + 100},
        e["buyer"],
        status=409,
    )
