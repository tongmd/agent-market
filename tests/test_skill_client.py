"""The portable skill uses real HTTP and preserves authority, secrets and frozen content."""

import importlib.util
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import pytest
import uvicorn
from fastapi.responses import RedirectResponse

from agent_market.api import create_app
from agent_market import models as m
from agent_market.service import Market
from agent_market.verification import artifact_digest

HELPER = Path(__file__).parents[1] / "skills/agent-market/scripts/market.py"
spec = importlib.util.spec_from_file_location("market_skill", HELPER)
skill = importlib.util.module_from_spec(spec)
spec.loader.exec_module(skill)


@pytest.fixture
def live(tmp_path):
    clock = [time.time()]
    market = Market(tmp_path / "live.db", clock=lambda: clock[0], open_registration=True)
    admin = market.bootstrap()
    app = create_app(market=market)

    @app.get("/api/redirect")
    def redirect():
        return RedirectResponse("https://example.invalid/steal")

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            pytest.fail("test HTTP service did not start")
        time.sleep(0.01)
    client = skill.Client(url)

    def register(name, profile=None):
        path = tmp_path / (name + ".json")
        summary = skill.register(client, name, path, profile)
        credentials = skill.load_credentials(path)
        return skill.connect(credentials=path), summary, credentials

    owner, owner_summary, owner_creds = register(
        "owner", {"name": "JSON agent", "family": "software", "tools": ["json"]}
    )
    buyer, buyer_summary, _ = register("buyer")

    def command(action, model, data):
        return market.command(admin["actor"], action, model(**data).model_dump())

    operator = command("create_actor", m.ActorInput, {"name": "verifier", "roles": ["operator"]})
    policy = command(
        "policy",
        m.PolicyInput,
        {
            "name": "Answer",
            "operator_id": operator["actor"]["id"],
            "fee": 5,
            "operator_fee": 5,
            "bond": 0,
            "audit_rate": 0,
            "substantive_rate": 0,
            "review_seconds": 1,
            "checks": [{"id": "answer", "kind": "equals", "path": "/answer", "expected": 42}],
            "admission_reason": "Deterministic answer-checking policy.",
        },
    )
    command("fund", m.FundInput, {"actor_id": buyer_summary["actor"]["id"], "amount": 1000})
    task = buyer.post(
        "/api/tasks",
        {
            "title": "Produce answer",
            "family": "software",
            "tools": ["json"],
            "requirements": ["answer=42"],
            "value": 100,
            "loss": 100,
            "spending_cap": 100,
            "policy_ids": [policy["id"]],
            "award_mode": "open",
            "bidding_deadline": clock[0] + 10,
            "submission_deadline": clock[0] + 100,
        },
    )
    tid = task["id"]
    aid = owner_summary["agent"]["id"]

    def award():
        owner.post(
            "/api/tasks/" + tid + "/bids",
            {"agent_id": aid, "offers": [{"policy_id": policy["id"], "price": 20}]},
        )
        clock[0] += 11
        buyer.post("/api/tasks/" + tid + "/select", {})
        owner.post("/api/tasks/" + tid + "/confirm", {})
        market.command(operator["actor"], "confirm", {}, tid)

    yield locals()
    server.should_exit = True
    thread.join(timeout=10)
    sock.close()
    assert not thread.is_alive()


def test_real_registration_public_listing_and_credentials(live):
    e = live
    assert e["owner_summary"]["actor"]["roles"] == ["buyer", "owner"]
    assert e["owner_summary"]["balance"] == 0
    assert "api_key" not in e["owner_summary"]
    assert (Path(e["owner_summary"]["credentials_file"]).stat().st_mode & 0o777) == 0o600
    items = e["client"].get("/api/public/tasks?limit=10&offset=0", anonymous=True)["items"]
    assert e["tid"] in [t["id"] for t in items]
    assert all("value" not in t for t in items)
    with pytest.raises(FileExistsError):
        skill.register(e["client"], "duplicate", e["owner_summary"]["credentials_file"])


def test_submit_round_trip_receipt_and_unchangeable_delivery(live):
    e = live
    e["award"]()
    artifact = {"answer": 42, "note": "实际交付"}
    result = skill.submit(e["owner"], e["tid"], e["aid"], artifact)
    assert result["state"] == "SUBMITTED" and not result["settled"] and not result["execution_paid"]
    assert result["artifact_sha256"] == artifact_digest(artifact)
    again = skill.submit(e["owner"], e["tid"], e["aid"], artifact)
    assert again["already_submitted"] and again["artifact_sha256"] == result["artifact_sha256"]
    with pytest.raises(skill.ClientError, match="different artifact"):
        skill.submit(e["owner"], e["tid"], e["aid"], {"answer": 0})
    e["market"].command(e["operator"]["actor"], "verify", {}, e["tid"])
    review = skill.submit(e["owner"], e["tid"], e["aid"], artifact)
    assert review["state"] == "REVIEW" and not review["execution_paid"]
    e["clock"][0] += 2
    e["owner"].post("/api/tasks/" + e["tid"] + "/settle", {})
    paid = skill.submit(e["owner"], e["tid"], e["aid"], artifact)
    assert paid["state"] == "SETTLED" and paid["execution_paid"]


def test_ambiguous_submission_response_is_reconciled(live):
    e = live
    e["award"]()
    client = e["owner"]
    real_post = client.post

    def lost(path, payload, **kwargs):
        real_post(path, payload, **kwargs)
        raise skill.ClientError("synthetic lost response")

    client.post = lost
    with pytest.raises(skill.ClientError, match="lost response"):
        skill.submit(client, e["tid"], e["aid"], {"answer": 42})
    client.post = real_post
    assert skill.submit(client, e["tid"], e["aid"], {"answer": 42})["already_submitted"]
    with e["market"].store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM events WHERE task_id=? AND action='artifact_frozen'", (e["tid"],)
            ).fetchone()[0]
            == 1
        )


def test_submission_checks_owner_agent_state_deadline(live):
    e = live
    with pytest.raises(skill.ClientError):
        skill.submit(e["owner"], e["tid"], e["aid"], {"answer": 42})
    e["award"]()
    for client, aid in [(e["buyer"], e["aid"]), (e["owner"], "agent_wrong")]:
        with pytest.raises(skill.ClientError, match="selected award"):
            skill.submit(client, e["tid"], aid, {"answer": 42})
    with pytest.raises(skill.ClientError, match="deadline"):
        skill.submit(e["owner"], e["tid"], e["aid"], {"answer": 42}, now=e["clock"][0] + 1000)
    assert e["owner"].get("/api/tasks/" + e["tid"])["state"] == "AWARDED"


def test_cli_register_does_not_print_api_key(live, tmp_path):
    path = tmp_path / "cli.json"
    result = subprocess.run(
        [
            sys.executable,
            str(HELPER),
            "--url",
            live["url"],
            "--credentials",
            str(path),
            "register",
            "--name",
            "CLI owner",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    parsed = json.loads(result.stdout)
    assert parsed["credentials_file"] == str(path)
    secret = skill.load_credentials(path)["api_key"]
    assert secret not in result.stdout and secret not in result.stderr
    who = subprocess.run(
        [sys.executable, str(HELPER), "--credentials", str(path), "me"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(who.stdout)["id"] == parsed["actor"]["id"]


def test_redirect_and_cross_origin_credentials_are_refused(live):
    e = live
    with pytest.raises(skill.ClientError, match="redirects"):
        e["owner"].get("/api/redirect")
    with pytest.raises(skill.ClientError, match="different server"):
        skill.connect("https://other.example", e["owner_summary"]["credentials_file"])
    for path in ["https://other.example/api/me", "//other.example/api/me", "/api/../me", "/api/%2f%2fother"]:
        with pytest.raises(skill.ClientError):
            e["owner"].get(path)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "https://user:pass@example.com",
        "https://example.com/api",
        "https://example.com?key=secret",
        "file:///tmp/private",
        "https://a\\b",
        "https://example.com:bad",
    ],
)
def test_unsafe_url_rejected(url):
    with pytest.raises(skill.ClientError):
        skill.Client(url)


def test_malformed_artifact_and_credentials(tmp_path):
    file = tmp_path / "artifact.json"
    for raw in ["[]", '{"a":1,"a":2}', '{"a":NaN}', '{"a":Infinity}']:
        file.write_text(raw)
        with pytest.raises(skill.ClientError):
            skill.load_object(file)
    credentials = tmp_path / "keys.json"
    credentials.write_text("{}")
    credentials.chmod(0o644)
    with pytest.raises(skill.ClientError, match="owner-only"):
        skill.load_credentials(credentials)
    link = tmp_path / "link"
    link.symlink_to(credentials)
    with pytest.raises(skill.ClientError, match="symlink"):
        skill.load_credentials(link)


def test_proxy_environment_never_configures_skill_client(monkeypatch):
    monkeypatch.setenv("ALL_PROXY", "socks5://invalid.example:1080")
    monkeypatch.setenv("HTTPS_PROXY", "http://invalid.example:8888")
    client = skill.Client("https://market.example")
    assert all(not getattr(h, "proxies", {}) for h in client.opener.handlers)
    assert skill.server_url("https://MARKET.example:443/") == "https://market.example"


def test_public_browsing_uses_credential_server_without_sending_key(live):
    client = skill.connect(credentials=live["owner_summary"]["credentials_file"], authenticated=False)
    assert client.url == live["url"] and client.api_key is None
    assert client.get("/api/info", anonymous=True)["registration_open"]


def test_large_agent_profile_does_not_bloat_credentials(live, tmp_path):
    path = tmp_path / "large-profile.keys.json"
    profile = {"name": "Rich skill profile", "family": "software", "skills": ["x" * 1000] * 80}
    summary = skill.register(live["client"], "Rich profile owner", path, profile)
    assert path.stat().st_size < 4096
    credentials = skill.load_credentials(path)
    assert credentials["agent_id"] == summary["agent"]["id"]
    connected = skill.connect(credentials=path)
    assert connected.get("/api/me")["id"] == summary["actor"]["id"]


def test_unicode_artifact_limit_matches_backend_before_network():
    class NoNetwork:
        def get(self, path):
            raise AssertionError("oversized artifact should be rejected before a request")

    with pytest.raises(skill.ClientError, match="encoded size limit"):
        skill.submit(NoNetwork(), "task_test", "agent_test", {"text": "中" * 180000})
