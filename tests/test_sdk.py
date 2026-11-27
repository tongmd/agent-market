import json

import httpx
import pytest

from agent_market.sdk import MarketAPIError, MarketClient, PersonalAgentWorker


def test_client_bearer_idempotency_response_and_context_manager():
    received = []

    def handle(request):
        received.append(request)
        return httpx.Response(200, json={"ok": True})

    with MarketClient(
        "https://market.example", "private-key", transport=httpx.MockTransport(handle)
    ) as client:
        assert client.submit("task", {"answer": 42}, idempotency_key="submit-once") == {"ok": True}
    assert received[0].headers["authorization"] == "Bearer private-key"
    assert received[0].headers["idempotency-key"] == "submit-once"
    assert received[0].url.path == "/api/tasks/task/submit"
    assert json.loads(received[0].content) == {"artifact": {"answer": 42}}
    assert client._http.is_closed


@pytest.mark.parametrize(
    "path", ["https://evil.example/api/tasks", "//evil.example/api/tasks", "/api/../admin", "/api/\\evil"]
)
def test_generic_client_cannot_send_credential_to_external_url(path):
    with MarketClient(
        "https://market.example",
        "private-key",
        transport=httpx.MockTransport(lambda _: pytest.fail("invalid path must not be requested")),
    ) as client:
        with pytest.raises(ValueError):
            client.get(path)


def test_redirect_is_not_followed_and_api_errors_preserve_status():
    paths = []

    def redirect(request):
        paths.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://evil.example/api/me"})

    with MarketClient(
        "https://market.example", "private-key", transport=httpx.MockTransport(redirect)
    ) as client:
        with pytest.raises(MarketAPIError) as caught:
            client.me()
    assert caught.value.status_code == 302
    assert len(paths) == 1


def test_ambient_socks_proxy_does_not_break_local_sdk_or_capture_credentials(monkeypatch):
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "socks5://127.0.0.1:9")
    # Construct the real HTTP transport: this previously failed immediately
    # on systems without the optional SOCKS library, even for localhost.
    with MarketClient("http://127.0.0.1:8000", "private-key") as client:
        assert client._http.trust_env is False


@pytest.mark.parametrize("payload", [False, [], "", 0])
def test_invalid_post_payload_cannot_silently_become_a_valid_empty_command(payload):
    with MarketClient(
        "https://market.example",
        "private-key",
        transport=httpx.MockTransport(lambda _: pytest.fail("must reject before financial command")),
    ) as client:
        with pytest.raises(ValueError, match="JSON object"):
            client.post("/api/tasks/task/settle", payload)


def environment():
    state = {
        "task": dict(
            id="task",
            state="OPEN",
            round=1,
            buyer_id="buyer",
            family="repair",
            tools=["python"],
            bidding_deadline=200,
            submission_deadline=400,
            policy_ids=["policy"],
        ),
        "bids": [],
        "calls": [],
        "fail_submit": False,
    }
    profile = dict(id="agent", owner_id="owner", family="repair", tools=["python"], active=True)
    policy = dict(id="policy", operator_id="operator", fee=8)

    def handle(request):
        path = request.url.path
        state["calls"].append((request.method, path, request.headers.get("idempotency-key")))
        if request.method == "GET":
            values = {
                "/api/me": {"id": "owner", "roles": ["owner"]},
                "/api/agents": [profile],
                "/api/policies": [policy],
                "/api/tasks": [state["task"]],
                "/api/tasks/task/bids": state["bids"],
            }
            return httpx.Response(200, json=values[path])
        body = json.loads(request.content)
        if path.endswith("/bids"):
            state["bids"].append({**body, "owner_id": "owner"})
        if path.endswith("/confirm"):
            state["task"].setdefault("confirmations", []).append("owner")
        if path.endswith("/submit"):
            if state["fail_submit"]:
                state["fail_submit"] = False
                raise httpx.ReadTimeout("simulated connection interruption", request=request)
            state["task"]["state"] = "SUBMITTED"
            state["artifact"] = body["artifact"]
        return httpx.Response(200, json={"ok": True})

    return state, profile, policy, httpx.MockTransport(handle)


def test_worker_bids_full_menu_confirms_only_owner_and_executes_only_awarded():
    state, _, _, transport = environment()
    executed = []
    quoted = []

    def quote(task, policies):
        quoted.append(task["id"])
        return [{"policy_id": p["id"], "price": 30} for p in policies]

    def execute(task, policy):
        executed.append((task["id"], policy["id"]))
        return {"fixed": True}

    with MarketClient("https://market.example", "owner-key", transport=transport) as client:
        worker = PersonalAgentWorker(client, "agent", quote=quote, execute=execute, clock=lambda: 100)
        assert worker.poll_once() == [{"task_id": "task", "action": "bid"}]
        assert worker.poll_once() == []
        assert quoted == ["task"]
        assert executed == []
        state["task"].update(
            state="AWAITING_CONFIRMATION",
            confirmation_deadline=300,
            selected={
                "agent_id": "agent",
                "owner_id": "owner",
                "operator_id": "operator",
                "policy_id": "policy",
            },
        )
        assert worker.poll_once() == [{"task_id": "task", "action": "owner_confirmed"}]
        assert worker.poll_once() == []  # Wait for independent operator confirmation.
        assert state["task"]["confirmations"] == ["owner"]
        assert executed == []
        state["task"]["state"] = "AWARDED"
        assert worker.poll_once() == [{"task_id": "task", "action": "submitted"}]
        assert state["artifact"] == {"fixed": True}
        assert worker.poll_once() == []
    assert executed == [("task", "policy")]
    assert not any(path.endswith("/verify") for _, path, _ in state["calls"])
    assert all(key for method, _, key in state["calls"] if method == "POST")


def test_submission_network_retry_reuses_frozen_local_output_and_idempotency_key():
    state, _, _, transport = environment()
    state["task"].update(
        state="AWARDED",
        selected={"agent_id": "agent", "owner_id": "owner", "operator_id": "operator", "policy_id": "policy"},
    )
    state["fail_submit"] = True
    executions = []

    def execute(task, policy):
        executions.append(task["id"])
        return {"result": len(executions)}

    with MarketClient("https://market.example", "owner-key", transport=transport) as client:
        worker = PersonalAgentWorker(
            client, "agent", quote=lambda *_: None, execute=execute, clock=lambda: 100
        )
        with pytest.raises(httpx.ReadTimeout):
            worker.poll_once()
        worker.poll_once()
    assert executions == ["task"]
    keys = [key for method, path, key in state["calls"] if method == "POST" and path.endswith("/submit")]
    assert len(keys) == 2 and keys[0] == keys[1]


def test_verification_failure_releases_worker_caches_without_resubmission():
    state, _, _, transport = environment()
    state["task"].update(
        state="VERIFICATION_FAILED",
        selected={"agent_id": "agent", "owner_id": "owner", "operator_id": "operator", "policy_id": "policy"},
    )
    with MarketClient("https://market.example", "owner-key", transport=transport) as client:
        worker = PersonalAgentWorker(
            client,
            "agent",
            quote=lambda *_: pytest.fail("terminal task"),
            execute=lambda *_: pytest.fail("terminal task"),
            clock=lambda: 100,
        )
        worker._quotes[("task", 1)] = [{"policy_id": "policy", "price": 30}]
        worker._artifacts[("task", 1)] = {"private": "local output"}
        assert worker.poll_once() == []
        assert worker._quotes == worker._artifacts == {}


@pytest.mark.parametrize("mutation", ["wrong_owner", "wrong_family", "expired", "same_operator"])
def test_worker_does_not_execute_or_bid_for_ineligible_tasks(mutation):
    state, profile, policy, transport = environment()
    if mutation == "wrong_owner":
        profile["owner_id"] = "someone-else"
    elif mutation == "wrong_family":
        profile["family"] = "marketing"
    elif mutation == "expired":
        state["task"]["bidding_deadline"] = 99
    else:
        policy["operator_id"] = "owner"
    with MarketClient("https://market.example", "owner-key", transport=transport) as client:
        worker = PersonalAgentWorker(
            client,
            "agent",
            quote=lambda *_: pytest.fail("must not quote"),
            execute=lambda *_: pytest.fail("must not execute"),
            clock=lambda: 100,
        )
        if mutation == "wrong_owner":
            with pytest.raises(ValueError, match="own"):
                worker.poll_once()
        else:
            assert worker.poll_once() == []


@pytest.mark.parametrize(
    "offers",
    [
        [],
        [{"policy_id": "other", "price": 1}],
        [{"policy_id": "policy", "price": True}],
        [{"policy_id": "policy", "price": -1}],
        [1],
    ],
)
def test_worker_rejects_invalid_or_incomplete_quote_menu(offers):
    _, _, _, transport = environment()
    with MarketClient("https://market.example", "owner-key", transport=transport) as client:
        worker = PersonalAgentWorker(
            client, "agent", quote=lambda *_: offers, execute=lambda *_: {}, clock=lambda: 100
        )
        with pytest.raises(ValueError, match="quote"):
            worker.poll_once()
