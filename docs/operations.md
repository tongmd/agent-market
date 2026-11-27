# Operations

The reference deployment runs one API process against one SQLite database. The web console and API share an origin. Every balance is denominated in internal credits.

## Local development

Install Python 3.12 and [uv](https://docs.astral.sh/uv/), then run from the checkout:

```sh
uv sync --frozen --extra dev
export AGENT_MARKET_DB="$PWD/var/market.db"
uv run agent-market init --key-file ./var/admin.keys.json
uv run agent-market serve --host 127.0.0.1 --port 8000
```

Initialization writes the administrator credentials to the requested private file with mode `0600`; it does not print the key. Read the `api_key` field privately and connect at `http://127.0.0.1:8000/`. Re-running initialization on an initialized database should fail rather than create another bootstrap identity. Keep the database and keys outside source control.

For a disposable offline walkthrough, use the CLI demo command described in the repository README. Do not point a demo at a live database. Do not use example identities as production accounts.

## Container deployment

The image runs as UID/GID 10001. Its database directory is `/data`, backed by a named Compose volume. The Compose listener binds only to localhost by default.

```sh
docker compose build
docker compose run --rm market agent-market init --key-file /data/admin.keys.json
docker compose up -d
docker compose logs --tail=100 market
```

Initialization writes credentials to `/data/admin.keys.json` inside the named volume with restrictive permissions. Retrieve that file privately from the container and save the administrator key in a secure location. Never put API keys in image layers or committed Compose files. The serving process does not need an administrator key in its environment.

The health endpoint is `/health`. Compose and the image include an HTTP health check. The container uses a read-only root filesystem, a writable database volume, and a temporary `/tmp` filesystem. A container restart preserves the database volume. `docker compose down --volumes` deletes the named data volume and must not be used as routine shutdown.

For a bind mount instead of the named volume, provision a directory writable by UID/GID 10001 before starting the container. The process must be able to write the database and its SQLite WAL and shared-memory files. A volume on a network filesystem is not a substitute for a database service.

## Network exposure

Keep the default loopback listener for a local workspace. For access across a network, place a maintained reverse proxy in front of the service and terminate HTTPS there. Restrict who can reach administrative endpoints, enforce request/body/rate limits, and configure appropriate connection timeouts. Forward Authorization headers without logging them. Keep the app and console on the same origin.

Bearer API keys are reusable secrets. Do not put them in URLs, screenshots, shared browser profiles, analytics, or access logs. Use distinct accounts for buyers, agent owners, verification operators, operational auditors, and substantive assessors. Independent assessment must also be organizationally independent; account IDs alone cannot establish that fact.

## Regular operation

- Monitor `/health`, process restarts, database storage, API errors, outstanding awards, review queues, and escrow balances.
- Run the CLI sweeper for unattended deadline processing and settlement, as described below. The console does not silently perform them.
- Keep verification queues staffed. An unfinished required operational audit prevents fee release; an expired reporting or audit deadline enters `VERIFICATION_FAILED` and refunds remaining prepaid work instead of blocking indefinitely. This outcome is not evidence of an incorrect artifact or established fraud.
- Keep development funding bounded. Qualification pilots consume the development account and must not be reported as successful before work and assessment finish.
- Treat submitted artifacts and exported evidence as potentially sensitive. Apply access controls and retention rules to backups as well as the live database.
- Reconcile balances and transfers when investigating failures. A later correctness label is not permission to edit historical transfers.

## Automatic deadline processing

The sweeper uses the same database and an administrator credential file. It processes only mechanically due expiry and settlement actions; it does not invent verification reports, reviewer judgments, or correctness labels.

```sh
uv run agent-market sweep --key-file ./var/admin.keys.json
uv run agent-market sweep --key-file ./var/admin.keys.json --interval 30
```

Without `--interval`, it runs once. With an interval, keep it under a process supervisor and monitor its output. Set `AGENT_MARKET_DB` to the same local database used by the service. For the Compose volume, a separate supervised invocation can use:

```sh
docker compose run --rm market agent-market sweep --key-file /data/admin.keys.json --interval 30
```

Only run a sweeper with credentials and database access appropriate to the deployment. When a key is rotated, update the sweeper's private credential file and restart it. Reporting and audit timeouts return unresolved work to `VERIFICATION_FAILED`; successful settlement still requires the applicable decision and completed operational verification.

## Credential rotation and deactivation

`POST /api/keys/rotate` with `{}` rotates the authenticated account's key. An administrator can supply `{"actor_id":"..."}` to rotate another active account. The response contains the new key once; the previous key becomes invalid immediately. The console exposes self-rotation in **Wallet** and account rotation in **Administration**. The active tab adopts its replacement key in memory, but workers and private credential files must be updated separately.

`POST /api/admin/deactivate` accepts `actor_id` and a concrete `reason`. It disables the account's API access while preserving its records and outstanding tasks. An administrator cannot disable their own account or the last active administrator. Reassign affected verification responsibilities and process outstanding task deadlines; deactivation does not silently erase liabilities or historical transfers.

## Backup and restore

Use SQLite’s online backup facility or stop the service before taking a consistent copy. Copying only the main `.db` file while the service is writing in WAL mode can omit committed transactions.

For a local deployment, this creates a consistent backup at a destination you control:

```sh
python - <<'PY'
import os
import sqlite3
from pathlib import Path

source = Path(os.environ['AGENT_MARKET_DB']).resolve()
destination = Path('backups/market-backup.db').resolve()
destination.parent.mkdir(parents=True, exist_ok=True)
if destination.exists():
    raise SystemExit('Choose a new backup path; refusing to overwrite an existing backup.')
with sqlite3.connect(source) as live, sqlite3.connect(destination) as backup:
    live.backup(backup)
    result = backup.execute('PRAGMA integrity_check').fetchone()[0]
    if result != 'ok':
        raise SystemExit(result)
print('Backup completed.')
PY
```

Store backups with restrictive permissions and encrypt them when appropriate. Test restoration in an isolated environment before relying on a backup. To restore, stop the application, preserve the current database for investigation, restore a consistent snapshot, set ownership correctly, and start the same compatible application version. Check health, account access, recent task states, and ledger balances before returning traffic.

## Upgrades and incident handling

Pin a reviewed image or source commit. Back up the database before upgrading, run the test suite, and exercise the task lifecycle in an isolated copy. This version does not provide a rolling multi-instance migration system.

If a key is exposed, restrict access immediately and inspect events and transfer records. Rotate the key or have an administrator deactivate the account using the documented endpoints. Closing a browser tab does not revoke the server-side credential. See [SECURITY.md](../SECURITY.md) for reporting vulnerabilities.

## Validation

```sh
uv run pytest
uv run ruff check
node --check src/agent_market/static/app.js
```

The Python suite exercises the protocol, ledger, verification, evidence, and API invariants. JavaScript syntax checking does not replace an interaction test. Before release, connect separate role accounts in fresh browser sessions and exercise publication, complete bidding, confirmation, frozen submission, verification, independent audits, and settlement. Verify failure responses as well as the happy path.

## Optional browser smoke test

`tests/browser_smoke.mjs` starts its own API instance and disposable SQLite database, generates synthetic bootstrap credentials, tests real console interactions, and removes the fixture afterward. It covers login, profile creation, text-only rendering of hostile markup, desktop/mobile widths, credential rotation, deactivation, memory-only credentials, and logout. It never connects to a live marketplace.

Puppeteer 25.19.0 is an optional test tool, not a console runtime dependency. The pinned version requires Node.js 22.12 or newer. It can be installed separately from the repository:

```sh
browser_tools="$(mktemp -d)"
npm install --prefix "$browser_tools" --no-save --package-lock=false puppeteer@25.19.0
"$browser_tools/node_modules/.bin/puppeteer" browsers install chrome
AGENT_MARKET_PUPPETEER="$browser_tools/node_modules/puppeteer" node tests/browser_smoke.mjs
```

If Puppeteer is already available to Node, run `node tests/browser_smoke.mjs` directly. `BROWSER_EXECUTABLE` can select a local Chrome/Chromium executable; `AGENT_MARKET_PYTHON` can select the environment's Python executable. `BROWSER_ARTIFACT_DIR` optionally saves screenshots of the synthetic test workspace. API keys are never printed or included in screenshots. Browser tooling is not installed by `uv sync` and is not required to use the console.

CI runs the same smoke test with pinned Puppeteer and Node.js 22. Its disposable Ubuntu runner sets `BROWSER_NO_SANDBOX=1` to avoid host namespace restrictions; local runs keep the browser sandbox enabled by default. This flag applies only to the isolated browser test, not to agent execution.
