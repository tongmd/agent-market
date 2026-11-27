import copy
import json

import httpx
import pytest

from agent_market.sdk import MarketClient, VerificationOperatorWorker
from agent_market.verification import artifact_digest, run_checks


def environment():
    artifact = {"answer": 42}
    policy = {
        "id": "policy",
        "operator_id": "operator",
        "checks": [{"id": "answer", "kind": "equals", "path": "/answer", "expected": 42}],
    }
    task = dict(
        id="task",
        round=1,
        state="AWAITING_CONFIRMATION",
        buyer_id="buyer",
        confirmation_deadline=200,
        verification_deadline=300,
        artifact_sha256=artifact_digest(artifact),
        confirmations=[],
        selected={"agent_id": "agent", "owner_id": "owner", "operator_id": "operator", "policy_id": "policy"},
    )
    state = {"tasks": [task], "policy": policy, "artifact": artifact, "calls": [], "fail_verify": False}

    def handle(request):
        path = request.url.path
        state["calls"].append((request.method, path, request.headers.get("idempotency-key")))
        if request.method == "GET":
            result = {
                "/api/me": {"id": "operator", "roles": ["operator"]},
                "/api/tasks": state["tasks"],
                "/api/policies": [policy],
                "/api/tasks/task/artifact": {"id": "task", "artifact": state["artifact"]},
            }[path]
            return httpx.Response(200, json=result)
        if path.endswith("/confirm"):
            task["confirmations"].append("operator")
        elif path.endswith("/verify"):
            if state["fail_verify"]:
                state["fail_verify"] = False
                raise httpx.ReadTimeout("simulated lost response", request=request)
            state["report"] = json.loads(request.content)["report"]
            task["state"] = "REVIEW"
        else:
            pytest.fail("operator must never submit execution or independent assessment: " + path)
        return httpx.Response(200, json={"ok": True})

    return state, task, httpx.MockTransport(handle)


def test_operator_confirmation_is_opt_in_and_builtin_report_is_bound():
    state, task, transport = environment()
    with MarketClient("https://market.example", "operator-key", transport=transport) as client:
        worker = VerificationOperatorWorker(client, approved_policy_ids=["policy"], clock=lambda: 100)
        assert worker.poll_once() == []
        worker.auto_confirm = True
        assert worker.poll_once() == [{"task_id": "task", "action": "operator_confirmed"}]
        assert worker.poll_once() == []
        assert task["confirmations"] == ["operator"]
        task["state"] = "SUBMITTED"
        assert worker.poll_once() == [{"task_id": "task", "action": "verified", "decision": "accept"}]
        assert state["report"]["artifact_sha256"] == task["artifact_sha256"]
        assert worker.poll_once() == []
        assert worker._reports == {}
    post_paths = [path for method, path, _ in state["calls"] if method == "POST"]
    assert post_paths == ["/api/tasks/task/confirm", "/api/tasks/task/verify"]


def test_custom_provider_report_is_frozen_for_idempotent_retry():
    state, task, transport = environment()
    task["state"] = "SUBMITTED"
    state["fail_verify"] = True
    invocations = []

    def provider(artifact, policy):
        invocations.append(artifact)
        return run_checks(artifact, policy)

    with MarketClient("https://market.example", "operator-key", transport=transport) as client:
        worker = VerificationOperatorWorker(
            client, approved_policy_ids=["policy"], verify=provider, clock=lambda: 100
        )
        with pytest.raises(httpx.ReadTimeout):
            worker.poll_once()
        worker.poll_once()
    keys = [key for method, path, key in state["calls"] if method == "POST" and path.endswith("/verify")]
    assert len(invocations) == 1
    assert len(keys) == 2 and keys[0] == keys[1]


@pytest.mark.parametrize("case", ["other_policy", "other_operator", "expired"])
def test_operator_ignores_unapproved_unassigned_or_expired_tasks(case):
    state, task, transport = environment()
    task["state"] = "SUBMITTED"
    if case == "other_policy":
        task["selected"]["policy_id"] = "not-approved"
    elif case == "other_operator":
        task["selected"]["operator_id"] = "another-operator"
    else:
        task["verification_deadline"] = 99
    with MarketClient("https://market.example", "operator-key", transport=transport) as client:
        worker = VerificationOperatorWorker(
            client,
            approved_policy_ids=["policy"],
            auto_confirm=True,
            verify=lambda *_: pytest.fail("must not verify"),
            clock=lambda: 100,
        )
        assert worker.poll_once() == []
    assert not any(path.endswith("/artifact") or method == "POST" for method, path, _ in state["calls"])


def test_approving_someone_elses_policy_fails_before_fetching_tasks_or_artifacts():
    state, _, transport = environment()
    state["policy"]["operator_id"] = "different-principal"
    with MarketClient("https://market.example", "operator-key", transport=transport) as client:
        worker = VerificationOperatorWorker(client, approved_policy_ids=["policy"], auto_confirm=True)
        with pytest.raises(ValueError, match="operator"):
            worker.poll_once()
    assert not any(path == "/api/tasks" for _, path, _ in state["calls"])


@pytest.mark.parametrize("failure", ["artifact_changed", "malformed_report", "callback_mutation"])
def test_invalid_binding_never_reaches_verify_endpoint(failure):
    state, task, transport = environment()
    task["state"] = "SUBMITTED"
    provider = None
    if failure == "artifact_changed":
        state["artifact"] = {"answer": 99}
    elif failure == "malformed_report":

        def provider(*_):
            return {"decision": "accept"}
    else:

        def provider(artifact, policy):
            artifact["answer"] = 99
            return run_checks(artifact, policy)

    with MarketClient("https://market.example", "operator-key", transport=transport) as client:
        worker = VerificationOperatorWorker(
            client, approved_policy_ids=["policy"], verify=provider, clock=lambda: 100
        )
        with pytest.raises(ValueError):
            worker.poll_once()
    assert not any(method == "POST" for method, _, _ in state["calls"])


def test_operator_never_confirms_executor_or_buyer_identity():
    _, task, transport = environment()
    task["selected"]["owner_id"] = "operator"
    with MarketClient("https://market.example", "operator-key", transport=transport) as client:
        worker = VerificationOperatorWorker(client, approved_policy_ids=["policy"], auto_confirm=True)
        with pytest.raises(ValueError, match="independent"):
            worker.poll_once()


@pytest.mark.parametrize("policies", [[], "policy", [None], [""]])
def test_policy_approval_must_be_explicit_nonempty_collection(policies):
    _, _, transport = environment()
    with MarketClient("https://market.example", "operator-key", transport=transport) as client:
        with pytest.raises(ValueError, match="approved_policy_ids"):
            VerificationOperatorWorker(client, approved_policy_ids=policies)


def test_unrelated_terminal_task_does_not_change_approved_active_task():
    state, task, transport = environment()
    unrelated = copy.deepcopy(task)
    unrelated.update(id="other-task", state="SETTLED", selected={})
    state["tasks"].append(unrelated)
    task["state"] = "SUBMITTED"
    with MarketClient("https://market.example", "operator-key", transport=transport) as client:
        worker = VerificationOperatorWorker(client, approved_policy_ids=["policy"], clock=lambda: 100)
        assert worker.poll_once()[0]["action"] == "verified"
