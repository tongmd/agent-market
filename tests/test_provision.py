"""Public provisioning must be repeatable, private and truth-preserving."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_market import models
from agent_market.audits import audit_report
from agent_market.db import Conflict, Forbidden
from agent_market.provision import provision
from agent_market.service import Market
from agent_market.verification import run_checks


@pytest.fixture
def setup(tmp_path):
    clock = [1_900_000_000.0]
    market = Market(tmp_path / "market.db", clock=lambda: clock[0], open_registration=True)
    admin = market.bootstrap()
    path = tmp_path / "service.keys.json"
    return market, admin, path, clock


def test_provision_creates_six_accounts_two_policies_and_no_credit(setup):
    market, admin, path, _ = setup
    result = provision(market, admin, path)
    assert result["created"] is True
    assert "api_key" not in json.dumps(result)
    assert path.stat().st_mode & 0o777 == 0o600
    manifest = json.loads(path.read_text())
    assert len(manifest["auditors"]) == 5 and len(manifest["policies"]) == 2
    assert result["approved_policy_ids"] == manifest["approved_policy_ids"]
    for policy in manifest["policies"].values():
        assert policy["fee"] == policy["operator_fee"] == policy["bond"] == 0
        assert policy["audit_rate"] == policy["substantive_rate"] == 1
        assert policy["review_seconds"] == 86400
    with market.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM actors").fetchone()[0] == 7
        assert c.execute("SELECT SUM(balance) FROM accounts").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM transfers").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM records WHERE kind='evidence'").fetchone()[0] == 0
        rows = json.dumps([dict(r) for r in c.execute("SELECT * FROM records")])
        assert manifest["operator"]["api_key"] not in rows


def test_provision_repeated_and_concurrent_calls_do_not_duplicate(setup):
    market, admin, path, _ = setup
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: provision(market, admin, path), range(3)))
    assert sum(x["created"] for x in results) == 1
    assert len({r["operator_id"] for r in results}) == 1
    before = path.read_bytes()
    assert provision(market, admin, path)["created"] is False
    assert path.read_bytes() == before
    with market.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM actors").fetchone()[0] == 7


def test_private_file_failure_rolls_back_all_provision_state(setup, monkeypatch):
    market, admin, path, _ = setup

    def fail(*_):
        raise OSError("cannot persist generated credentials")

    monkeypatch.setattr("agent_market.provision._write_private_exclusive", fail)
    with pytest.raises(OSError):
        provision(market, admin, path)
    with market.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM actors").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 0
    assert not path.exists()


def test_missing_stale_or_public_credentials_do_not_reprovision(setup):
    market, admin, path, _ = setup
    provision(market, admin, path)
    original = path.read_bytes()
    path.unlink()
    with pytest.raises(Conflict, match="credentials are missing"):
        provision(market, admin, path)
    path.write_bytes(original)
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        provision(market, admin, path)
    path.chmod(0o600)
    value = json.loads(path.read_text())
    value["approved_policy_ids"] = []
    path.write_text(json.dumps(value))
    with pytest.raises(Conflict, match="approved policy"):
        provision(market, admin, path)
    with market.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM actors").fetchone()[0] == 7


def test_unrelated_or_symlink_credential_file_is_never_overwritten(setup, tmp_path):
    market, admin, path, _ = setup
    target = tmp_path / "existing.keys.json"
    target.write_text("private unrelated content")
    path.symlink_to(target)
    with pytest.raises(Conflict):
        provision(market, admin, path)
    assert target.read_text() == "private unrelated content"
    with market.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM actors").fetchone()[0] == 1


def test_provision_requires_live_administrator_credentials(setup):
    market, admin, path, _ = setup
    public = market.register({"name": "Public account"}, "203.0.113.1")
    with pytest.raises(Forbidden):
        provision(market, public, path)
    assert not path.exists()
    provision(market, admin, path)
    manifest = json.loads(path.read_text())
    market.command(admin["actor"], "rotate_key", {"actor_id": manifest["operator"]["actor"]["id"]})
    with pytest.raises(Forbidden):
        provision(market, admin, path)


def test_generic_policy_never_calls_structural_success_semantic_completion(setup):
    market, admin, path, _ = setup
    provision(market, admin, path)
    manifest = json.loads(path.read_text())
    policy = manifest["policies"]["general"]
    artifact = {"summary": "Implemented requested change.", "deliverables": [{"path": "patch.diff"}]}
    report = run_checks(artifact, policy)
    assert report["checks"][0]["status"] == "pass"
    assert report["checks"][1]["status"] == "inconclusive"
    assert report["decision"] == "inconclusive"
    assert audit_report(artifact, policy, report)["valid"] is None
    assert run_checks({"summary": "", "deliverables": []}, policy)["decision"] == "reject"


def test_webhook_policy_validates_only_supplied_trace_invariants(setup):
    market, admin, path, _ = setup
    provision(market, admin, path)
    policy = json.loads(path.read_text())["policies"]["webhook"]
    artifact = {
        "summary": "Synthetic trace",
        "scenarios": [
            {
                "name": mode,
                "mode": mode,
                "deliveries": [{"event_id": "e1", "amount": 1}, {"event_id": "e1", "amount": 1}],
                "ledger": [{"event_id": "e1", "amount": 1}],
            }
            for mode in ["replay", "concurrent"]
        ],
    }
    report = run_checks(artifact, policy)
    assert report["decision"] == "accept"
    assert audit_report(artifact, policy, report)["valid"] is True
    artifact["scenarios"][1]["ledger"].append({"event_id": "e1", "amount": 1})
    assert run_checks(artifact, policy)["decision"] == "reject"


def test_zero_price_public_task_reaches_assigned_manual_review_without_minting(setup):
    market, admin, path, clock = setup
    provision(market, admin, path)
    manifest = json.loads(path.read_text())
    buyer = market.register({"name": "Buyer"}, "203.0.113.1")["actor"]
    owner = market.register(
        {"name": "Executor", "agent": {"name": "General agent", "family": "general"}}, "203.0.113.2"
    )
    operator = manifest["operator"]["actor"]
    policy = manifest["policies"]["general"]

    def cmd(actor, action, model, value, tid=None):
        return market.command(actor, action, model(**value).model_dump(), tid)

    task = cmd(
        buyer,
        "task",
        models.TaskInput,
        {
            "title": "Write a summary",
            "family": "general",
            "requirements": ["Explain the result."],
            "value": 10,
            "loss": 10,
            "spending_cap": 1,
            "policy_ids": [policy["id"]],
            "bidding_deadline": clock[0] + 10,
            "submission_deadline": clock[0] + 100,
            "award_mode": "open",
        },
    )
    tid = task["id"]
    cmd(
        owner["actor"],
        "bid",
        models.BidInput,
        {"agent_id": owner["agent"]["id"], "offers": [{"policy_id": policy["id"], "price": 0}]},
        tid,
    )
    clock[0] += 11
    cmd(buyer, "select", models.Input, {}, tid)
    cmd(owner["actor"], "confirm", models.Input, {}, tid)
    cmd(operator, "confirm", models.Input, {}, tid)
    cmd(
        owner["actor"],
        "submit",
        models.SubmitInput,
        {"artifact": {"summary": "A prepared answer", "deliverables": ["answer"]}},
        tid,
    )
    result = cmd(operator, "verify", models.VerifyInput, {}, tid)
    assert result["state"] == "REVIEW" and result["decision"] == "inconclusive"
    assignments = result["auditor_assignments"]
    assert assignments["operational"] != assignments["adjudication"]
    assert "substantive" not in assignments  # Hidden until settlement.
    with market.store.read() as c:
        assert c.execute("SELECT SUM(balance) FROM accounts").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM records WHERE kind='evidence'").fetchone()[0] == 0


def test_transaction_failure_removes_only_its_new_credential_file(setup, monkeypatch):
    from contextlib import contextmanager

    market, admin, path, _ = setup
    original = market.store.transaction

    @contextmanager
    def fail_commit():
        with original() as c:
            yield c
            raise OSError("transaction cannot commit")

    monkeypatch.setattr(market.store, "transaction", fail_commit)
    with pytest.raises(OSError):
        provision(market, admin, path)
    assert not path.exists()
    assert not list(path.parent.glob(".agent-market-credentials-*"))
    with market.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM actors").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 0
