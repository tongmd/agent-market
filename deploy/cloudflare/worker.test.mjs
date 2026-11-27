import assert from "node:assert/strict";
import test from "node:test";
import gateway from "./worker.mjs";
const env = {
  PUBLIC_HOST: "agents.example.test",
  ORIGIN_BASE: "https://origin.example.test/__agent_market_origin/",
  ORIGIN_TOKEN: "synthetic-test-token",
};
test("gateway preserves authenticated method/path/body and replaces spoofed forwarding headers", async () => {
  const original = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    assert.equal(String(url), "https://origin.example.test/__agent_market_origin/api/tasks?limit=5");
    assert.equal(init.method, "POST");
    assert.equal(init.redirect, "manual");
    assert.equal(init.headers.get("authorization"), "Bearer synthetic-owner");
    assert.equal(init.headers.get("x-agent-market-gateway"), env.ORIGIN_TOKEN);
    assert.equal(init.headers.get("x-agent-market-client-ip"), "203.0.113.10");
    assert.equal(init.headers.get("x-forwarded-for"), null);
    assert.equal(init.headers.get("host"), null);
    assert.equal(await new Response(init.body).text(), '{"artifact":{}}');
    return new Response('{"ok":true}', {headers: {"content-type": "application/json", "x-agent-market-gateway": "must-not-leak"}});
  };
  try {
    const request = new Request("https://agents.example.test/api/tasks?limit=5", {
      method: "POST", body: '{"artifact":{}}', headers: {
        Authorization: "Bearer synthetic-owner", "CF-Connecting-IP": "203.0.113.10",
        "X-Forwarded-For": "198.51.100.9", "X-Agent-Market-Client-IP": "198.51.100.9",
        "X-Agent-Market-Gateway": "spoofed", Host: "other.example.test",
      },
    });
    const response = await gateway.fetch(request, env);
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("x-agent-market-gateway"), null);
    assert.equal(response.headers.get("cache-control"), "no-store");
  } finally { globalThis.fetch = original; }
});
test("gateway refuses unconfigured or unrelated hostname traffic", async () => {
  assert.equal((await gateway.fetch(new Request("https://elsewhere.example.test/"), env)).status, 421);
  assert.equal((await gateway.fetch(new Request("https://agents.example.test/"), {...env, ORIGIN_TOKEN: ""})).status, 503);
});
test("upstream redirects stay on the public HTTPS hostname", async () => {
  const original = globalThis.fetch;
  globalThis.fetch = async () => new Response(null, { status: 307, headers: {
    location: "https://origin.example.test/__agent_market_origin/api/tasks?offset=2",
  }});
  try {
    const response = await gateway.fetch(new Request("https://agents.example.test/api/tasks/"), env);
    assert.equal(response.headers.get("location"), "https://agents.example.test/api/tasks?offset=2");
  } finally { globalThis.fetch = original; }
});
