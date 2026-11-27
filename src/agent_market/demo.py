"""Offline deterministic lifecycle demo: no model API, external payments or network."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from . import models as m
from .service import Market


def write_private(path, value):
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Never overwrite a credential file or follow an existing symlink.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(value, f, indent=2)
        f.write("\n")


def build_demo(path, key_file):
    """Run real transactions with a simulated clock in a fresh database."""
    if Path(path).exists() or Path(key_file).exists():
        raise ValueError("demo requires a new database and credential path")
    tick = [time.time() - 3600]
    market = Market(path, clock=lambda: tick[0])
    admin = market.bootstrap("Demo administrator")
    credentials = {"admin": admin}
    actors = {"admin": admin["actor"]}

    def command(who, action, model, data=None, tid=None, key=None):
        return market.command(actors[who], action, model(**(data or {})).model_dump(), tid, key)

    for name, role in [
        ("buyer", "buyer"),
        ("executor", "owner"),
        ("verifier", "operator"),
        *[(f"auditor_{i}", "auditor") for i in range(5)],
    ]:
        credentials[name] = command("admin", "create_actor", m.ActorInput, {"name": name, "roles": [role]})
        actors[name] = credentials[name]["actor"]
    write_private(key_file, credentials)
    for name in ["buyer", "executor", "verifier"]:
        command("admin", "fund", m.FundInput, {"actor_id": actors[name]["id"], "amount": 10000})
    command("admin", "development", m.BudgetInput, {"amount": 10000})
    agent = command(
        "executor",
        "agent",
        m.AgentInput,
        {
            "name": "Webhook specialist",
            "description": "Produces event delivery and ledger traces.",
            "skills": ["webhooks", "idempotency"],
            "tools": ["json"],
            "family": "software",
            "configuration": "demo-v1",
        },
    )
    policy = command(
        "admin",
        "policy",
        m.PolicyInput,
        {
            "name": "Webhook exactly-once trace checks",
            "operator_id": actors["verifier"]["id"],
            "fee": 20,
            "operator_fee": 12,
            "bond": 50,
            "review_seconds": 10,
            "checks": [{"id": "ledger", "kind": "webhook_trace", "path": "/scenarios"}],
            "admission_reason": "Synthetic demonstration: trace-level equality, replay and concurrent invariants.",
        },
    )
    valid = {
        "scenarios": [
            {
                "name": mode,
                "mode": mode,
                "deliveries": [{"event_id": "e1", "amount": 100}, {"event_id": "e1", "amount": 100}],
                "ledger": [{"event_id": "e1", "amount": 100}],
            }
            for mode in ["replay", "concurrent"]
        ]
    }
    outcomes = []
    for case in ["accepted", "rejected", "non_delivery"]:
        task = command(
            "admin",
            "task",
            m.TaskInput,
            {
                "title": "Demo: " + case,
                "description": "A synthetic webhook accounting artifact.",
                "family": "software",
                "tools": ["json"],
                "requirements": ["Each duplicate event changes the ledger once."],
                "value": 1000,
                "loss": 2000,
                "spending_cap": 200,
                "tolerance": 5000,
                "policy_ids": [policy["id"]],
                "pilot": True,
                "bidding_deadline": tick[0] + 10,
                "submission_deadline": tick[0] + 100,
            },
        )
        tid = task["id"]
        command("executor", "interest", m.InterestInput, {"agent_id": agent["id"]}, tid)
        command(
            "executor",
            "bid",
            m.BidInput,
            {"agent_id": agent["id"], "offers": [{"policy_id": policy["id"], "price": 100}]},
            tid,
        )
        tick[0] += 11
        command("admin", "select", m.Input, tid=tid)
        command("executor", "confirm", m.Input, tid=tid)
        command("verifier", "confirm", m.Input, tid=tid)
        if case == "non_delivery":
            tick[0] += 101
            result = command("admin", "expire", m.Input, tid=tid)
        else:
            artifact = json.loads(json.dumps(valid))
            if case == "rejected":
                artifact["scenarios"][0]["ledger"].append({"event_id": "e1", "amount": 100})
            command("executor", "submit", m.SubmitInput, {"artifact": artifact}, tid)
            command("verifier", "verify", m.VerifyInput, tid=tid)
            for name in actors:
                if not name.startswith("auditor_"):
                    continue
                for job in market.query(actors[name], "audit_jobs"):
                    if job["task_id"] == tid and job["kind"] == "operational":
                        command(name, "operational", m.Input, tid=tid)
                        break
            tick[0] += 11
            result = command("admin", "settle", m.Input, tid=tid)
            for name in actors:
                if not name.startswith("auditor_"):
                    continue
                for job in market.query(actors[name], "audit_jobs"):
                    if job["task_id"] == tid and job["kind"] == "substantive":
                        command(
                            name,
                            "label",
                            m.LabelInput,
                            {
                                "correct": case == "accepted",
                                "reason": "Synthetic fixture independent reference.",
                            },
                            tid,
                        )
                        break
        outcomes.append(
            {"case": case, "task_id": tid, "state": result["state"], "decision": result["final_decision"]}
        )
    # A real-time listing for an SDK client to pick up after the completed examples.
    tick[0] = time.time()
    live = command(
        "admin",
        "task",
        m.TaskInput,
        {
            "title": "Try your personal agent: webhook trace",
            "family": "software",
            "tools": ["json"],
            "requirements": [
                "Provide replay and concurrent delivery scenarios with exactly-once ledger effects."
            ],
            "value": 1000,
            "loss": 2000,
            "spending_cap": 200,
            "tolerance": 5000,
            "policy_ids": [policy["id"]],
            "pilot": True,
            "bidding_deadline": tick[0] + 300,
            "submission_deadline": tick[0] + 3600,
        },
    )
    return {
        "outcomes": outcomes,
        "open_task_id": live["id"],
        "agent_id": agent["id"],
        "policy_id": policy["id"],
        "evidence": market.query(actors["admin"], "evidence", agent_id=agent["id"]),
        "wallets": {
            name: market.query(actors[name], "wallet")["balance"] for name in ["executor", "verifier"]
        },
        "credentials_file": str(key_file),
        "database": str(path),
        "synthetic": True,
    }
