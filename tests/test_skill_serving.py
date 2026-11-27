from fastapi.testclient import TestClient
from agent_market.api import create_app


def test_public_skill_discovery_and_assets(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MARKET_PUBLIC_URL", "https://market.example")
    client = TestClient(create_app(str(tmp_path / "market.db")))
    info = client.get("/api/info").json()
    assert info["public_url"] == "https://market.example"
    skill = client.get(info["skill"])
    assert skill.status_code == 200 and "name: agent-market" in skill.text
    assert client.get("/skills/agent-market/scripts/market.py").status_code == 200
    assert client.get("/skills/agent-market/references/workflow.md").status_code == 200
    assert client.get("/skill.md").status_code == 200
    assert client.get("/skills/../admin.keys.json").status_code == 404
