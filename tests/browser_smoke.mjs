/** Optional real-browser smoke test. Starts and removes its own local API/SQLite fixture.
 * Run after `uv sync --frozen --extra dev`: node tests/browser_smoke.mjs
 * Requires Puppeteer. Set AGENT_MARKET_PUPPETEER to a module path if installed separately.
 * Optional: BROWSER_EXECUTABLE, AGENT_MARKET_PYTHON, BROWSER_ARTIFACT_DIR.
 * BROWSER_NO_SANDBOX=1 is reserved for the isolated CI fixture.
 */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createRequire } from "node:module";
import { mkdtemp, readFile, writeFile, rm, mkdir } from "node:fs/promises";
import { existsSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import net from "node:net";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const project = fileURLToPath(new URL("..", import.meta.url));
let puppeteer;
try {
  puppeteer = require(process.env.AGENT_MARKET_PUPPETEER || "puppeteer");
} catch {
  throw new Error(
    "Install the optional Puppeteer browser test tool, or set AGENT_MARKET_PUPPETEER to its module path. See docs/operations.md.",
  );
}
const temporary = await mkdtemp(path.join(tmpdir(), "agent-market-browser-"));
const port = await new Promise((resolve, reject) => {
  const server = net.createServer();
  server.once("error", reject);
  server.listen(0, "127.0.0.1", () => {
    const port = server.address().port;
    server.close(() => resolve(port));
  });
});
const base = `http://127.0.0.1:${port}`;
const venvPython = path.join(
  project,
  ".venv",
  process.platform === "win32" ? "Scripts/python.exe" : "bin/python",
);
const python =
  process.env.AGENT_MARKET_PYTHON ||
  (existsSync(venvPython) ? venvPython : "python3");
const fixture = `import json, os, sys
from pathlib import Path
from agent_market.api import create_app
from agent_market.service import Market
import uvicorn
root = Path(sys.argv[1])
market = Market(str(root / 'market.db'), open_registration=True)
credentials = market.bootstrap('Browser smoke administrator')
fd = os.open(root / 'credentials.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, 'w') as stream:
    json.dump(credentials, stream)
uvicorn.run(create_app(market=market), host='127.0.0.1', port=int(sys.argv[2]), log_level='error', access_log=False)
`;
await writeFile(path.join(temporary, "fixture.py"), fixture, { mode: 0o600 });
const server = spawn(
  python,
  [path.join(temporary, "fixture.py"), temporary, String(port)],
  { cwd: project, stdio: ["ignore", "ignore", "pipe"] },
);
let serverError = "";
server.stderr.on("data", (chunk) => {
  serverError = (serverError + chunk.toString()).slice(-3000);
});
let spawnError;
server.once("error", (error) => {
  spawnError = error;
});
let browser;
const pause = (milliseconds) =>
  new Promise((resolve) => setTimeout(resolve, milliseconds));

try {
  let healthy = false;
  for (let attempt = 0; attempt < 100; attempt++) {
    if (spawnError || server.exitCode !== null)
      throw new Error(
        `Fixture failed to start: ${spawnError?.message || serverError}`,
      );
    try {
      const response = await fetch(`${base}/health`);
      if (response.ok) {
        healthy = true;
        break;
      }
    } catch {
      /* Server has not bound its socket yet. */
    }
    await pause(100);
  }
  assert(healthy, "Fixture did not become healthy within 10 seconds.");
  const credentials = JSON.parse(
    await readFile(path.join(temporary, "credentials.json"), "utf8"),
  );
  browser = await puppeteer.launch({
    headless: true,
    ...(process.env.BROWSER_EXECUTABLE
      ? { executablePath: process.env.BROWSER_EXECUTABLE }
      : {}),
    args: [
      "--disable-extensions",
      ...(process.env.BROWSER_NO_SANDBOX === "1"
        ? ["--no-sandbox", "--disable-setuid-sandbox"]
        : []),
    ],
  });
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.setViewport({ width: 1440, height: 1000 });
  await page.goto(base, { waitUntil: "networkidle0" });
  await page.waitForSelector("#registration-panel", { visible: true });
  assert.equal(
    await page.$eval('a[href="/skills/agent-market/SKILL.md"]', (node) =>
      node.getAttribute("href"),
    ),
    "/skills/agent-market/SKILL.md",
  );
  await page.type("#api-key", credentials.api_key);
  await page.click("#connect-form button");
  await page.waitForFunction(
    () => document.getElementById("connection-panel").hidden,
  );
  await page.waitForFunction(() =>
    [...document.querySelectorAll("h1")].some(
      (node) => node.textContent === "Task marketplace",
    ),
  );
  assert.equal(
    await page.$eval("#api-key", (node) => node.value),
    "",
    "Connection input must not retain the key.",
  );
  console.log("PASS real API authentication and empty catalog");

  const clickText = async (label) => {
    await page.waitForFunction(
      (text) =>
        [...document.querySelectorAll("button")].some(
          (node) => node.textContent.trim() === text,
        ),
      {},
      label,
    );
    await page.evaluate(
      (text) =>
        [...document.querySelectorAll("button")]
          .find((node) => node.textContent.trim() === text)
          .click(),
      label,
    );
  };
  await page.evaluate(() =>
    [...document.querySelectorAll(".nav-button")]
      .find((node) => node.textContent.includes("Agents"))
      .click(),
  );
  await clickText("+ Register agent");
  const agentName = "Smoke specialist <img src=x onerror=alert(1)>";
  for (const [name, value] of Object.entries({
    name: agentName,
    description: "Synthetic profile for a disposable browser integration test.",
    family: "browser-smoke",
    configuration: "fixture-v1",
    skills: "structured-output",
  })) {
    await page.$eval(
      `#field-${name}`,
      (node, value) => {
        node.value = value;
        node.dispatchEvent(new Event("input", { bubbles: true }));
      },
      value,
    );
  }
  const created = page.waitForResponse(
    (response) =>
      response.url() === `${base}/api/agents` &&
      response.request().method() === "POST",
  );
  await page.click("#dialog-submit");
  const response = await created;
  assert(
    response.ok(),
    `Agent creation failed with HTTP ${response.status()}.`,
  );
  await page.waitForFunction(
    () => !document.getElementById("action-dialog").open,
  );
  await page.waitForFunction(
    (name) =>
      [...document.querySelectorAll(".entity-card h3")].some(
        (node) => node.textContent === name,
      ),
    {},
    agentName,
  );
  assert.equal(
    await page.$(".entity-card img"),
    null,
    "Untrusted profile text must not become markup.",
  );
  console.log(
    "PASS profile creation and text-only rendering of untrusted content",
  );

  for (const [width, height] of [
    [1440, 1000],
    [390, 844],
    [320, 740],
  ]) {
    await page.setViewport({ width, height });
    if (process.env.BROWSER_ARTIFACT_DIR) {
      await mkdir(process.env.BROWSER_ARTIFACT_DIR, { recursive: true });
      await page.screenshot({
        path: path.join(
          process.env.BROWSER_ARTIFACT_DIR,
          `console-${width}.png`,
        ),
        fullPage: true,
      });
    }
    const overflow = await page.evaluate(() => ({
      present: document.documentElement.scrollWidth > innerWidth,
      elements: [...document.querySelectorAll("body *")]
        .filter(
          (node) =>
            node.getBoundingClientRect().right > innerWidth + 1 &&
            getComputedStyle(node).position !== "fixed",
        )
        .map((node) => `${node.tagName}.${node.className}`)
        .slice(0, 12),
    }));
    assert.equal(
      overflow.present,
      false,
      `Horizontal document overflow at ${width}px: ${overflow.elements.join(", ")}`,
    );
  }
  console.log("PASS desktop and mobile widths: 1440, 390, 320");
  await page.setViewport({ width: 1440, height: 1000 });
  await page.evaluate(() =>
    [...document.querySelectorAll(".nav-button")]
      .find((node) => node.textContent.includes("Wallet"))
      .click(),
  );
  await clickText("Rotate my API key");
  const rotationResponse = page.waitForResponse(
    (response) =>
      response.url() === `${base}/api/keys/rotate` &&
      response.request().method() === "POST",
  );
  await page.click("#dialog-submit");
  const rotatedResponse = await rotationResponse;
  assert(rotatedResponse.ok(), "Credential rotation failed.");
  const rotated = await rotatedResponse.json();
  await page.waitForFunction(
    () =>
      document.getElementById("dialog-title").textContent ===
      "Save the account key",
  );
  const oldCredential = await fetch(`${base}/api/me`, {
    headers: { Authorization: `Bearer ${credentials.api_key}` },
  });
  assert.equal(
    oldCredential.status,
    401,
    "Old key remains usable after rotation.",
  );
  const replacement = await fetch(`${base}/api/me`, {
    headers: { Authorization: `Bearer ${rotated.api_key}` },
  });
  assert(replacement.ok, "Replacement key does not authenticate.");
  await page.click("#dialog-close");
  assert.equal(
    await page.$(".one-time-key"),
    null,
    "Closing the credential dialog must remove its DOM content.",
  );
  const createActor = await fetch(`${base}/api/actors`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${rotated.api_key}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ name: "Disposable owner", roles: ["owner"] }),
  });
  assert(createActor.ok, "Unable to create disposable deactivation fixture.");
  const disposable = await createActor.json();
  await page.evaluate(() =>
    [...document.querySelectorAll(".nav-button")]
      .find((node) => node.textContent.includes("Administration"))
      .click(),
  );
  await clickText("Deactivate an account");
  await page.select("#field-actor_id", disposable.actor.id);
  await page.type(
    "#field-reason",
    "Disposable browser fixture has completed its purpose.",
  );
  const deactivated = page.waitForResponse(
    (response) =>
      response.url() === `${base}/api/admin/deactivate` &&
      response.request().method() === "POST",
  );
  await page.click("#dialog-submit");
  assert((await deactivated).ok(), "Account deactivation failed.");
  await page.waitForFunction(
    () => !document.getElementById("action-dialog").open,
  );
  const revoked = await fetch(`${base}/api/me`, {
    headers: { Authorization: `Bearer ${disposable.api_key}` },
  });
  assert.equal(
    revoked.status,
    401,
    "Deactivated account key still authenticates.",
  );
  console.log(
    "PASS key rotation, old-key revocation, one-time secret cleanup, and account deactivation",
  );
  assert.deepEqual(
    await page.evaluate(() => ({
      local: localStorage.length,
      session: sessionStorage.length,
    })),
    { local: 0, session: 0 },
  );
  await page.click("#disconnect");
  assert.equal(
    await page.$eval("#connection-panel", (node) => node.hidden),
    false,
  );
  assert.equal(await page.$eval("#api-key", (node) => node.value), "");
  assert.equal(
    await page.$(".entity-card"),
    null,
    "Disconnect must remove the account data from the view.",
  );
  const adminPost = async (route, body) => {
    const response = await fetch(`${base}/api/${route}`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${rotated.api_key}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(body),
    });
    assert(
      response.ok,
      `Failed to prepare public onboarding fixture: ${route}`,
    );
    return response.json();
  };
  const operator = await adminPost("actors", {
    name: "Public test operator",
    roles: ["operator"],
  });
  const policy = await adminPost("policies", {
    name: "Public exact-answer policy",
    operator_id: operator.actor.id,
    fee: 0,
    operator_fee: 0,
    bond: 0,
    review_seconds: 60,
    checks: [{ id: "answer", kind: "equals", path: "/answer", expected: 42 }],
    admission_reason: "Disposable browser onboarding fixture.",
  });
  for (const width of [1440, 390, 320]) {
    await page.setViewport({ width, height: 900 });
    assert.equal(
      await page.evaluate(
        () => document.documentElement.scrollWidth > innerWidth,
      ),
      false,
      `Public registration layout overflows at ${width}px`,
    );
  }
  await page.setViewport({ width: 1440, height: 1000 });
  await page.type(
    "#register-name",
    "Public owner <img src=x onerror=alert(1)>",
  );
  const signupResponse = page.waitForResponse(
    (response) =>
      response.url() === `${base}/api/register` &&
      response.request().method() === "POST",
  );
  await page.click("#register-form button");
  const signupHttp = await signupResponse;
  assert.equal(signupHttp.status(), 201);
  const signup = await signupHttp.json();
  assert.deepEqual(signup.actor.roles, ["buyer", "owner"]);
  assert.equal(signup.balance, 0);
  await page.waitForSelector(".one-time-key input");
  assert.equal(
    await page.$eval("#connection-panel", (node) => node.hidden),
    true,
  );
  assert.equal(
    await page.$eval(".one-time-key input", (node) => node.value),
    signup.api_key,
  );
  assert.equal(await page.$("#connection-status img"), null);
  assert.equal(
    await page.evaluate(() =>
      [...document.querySelectorAll(".nav-button")].some((node) =>
        node.textContent.includes("Administration"),
      ),
    ),
    false,
  );
  const forbiddenAdmin = await fetch(`${base}/api/admin/fund`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${signup.api_key}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ actor_id: signup.actor.id, amount: 1000 }),
  });
  assert.equal(forbiddenAdmin.status, 403);
  await page.click("#dialog-cancel");
  assert.equal(await page.$(".one-time-key input"), null);
  await clickText("+ Publish task");
  assert.equal(
    await page.$eval("#field-award_mode", (node) => node.value),
    "evidence",
  );
  await page.select("#field-award_mode", "open");
  for (const [name, value] of Object.entries({
    title: "Public newcomer task",
    description: "Return the requested JSON answer.",
    family: "software",
    requirements: "The answer equals 42.",
  }))
    await page.type(`#field-${name}`, value);
  await page.click(`#field-policy_ids input[value="${policy.id}"]`);
  const publication = page.waitForResponse(
    (response) =>
      response.url() === `${base}/api/tasks` &&
      response.request().method() === "POST",
  );
  await page.click("#dialog-submit");
  const publicationHttp = await publication;
  assert(publicationHttp.ok(), "Self-registered buyer could not publish.");
  const published = await publicationHttp.json();
  assert.equal(published.award_mode, "open");
  assert.equal(published.state, "OPEN");
  await page.waitForFunction(
    () => !document.getElementById("action-dialog").open,
  );
  assert.deepEqual(
    await page.evaluate(() => ({
      local: localStorage.length,
      session: sessionStorage.length,
    })),
    { local: 0, session: 0 },
  );
  await page.click("#disconnect");
  assert.equal(await page.$(".one-time-key input"), null);
  assert.deepEqual(errors, []);
  console.log(
    "PASS public self-registration, one-time key, role restriction, open-mode publication, and skill link",
  );
  console.log(
    "PASS no persistent browser credentials, logout clears data, no JavaScript errors",
  );
} finally {
  if (browser) await browser.close();
  if (server.exitCode === null) {
    server.kill("SIGTERM");
    for (let i = 0; i < 30 && server.exitCode === null; i++) await pause(100);
    if (server.exitCode === null) server.kill("SIGKILL");
  }
  await rm(temporary, { recursive: true, force: true });
}
