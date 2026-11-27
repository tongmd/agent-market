# Contributing

Contributions should make the marketplace protocol easier to run, inspect, and test. Open an issue for a substantial change to allocation, verification, evidence estimation, or payout semantics before implementing an incompatible protocol change.

## Development setup

Use Python 3.12 and uv:

```sh
uv sync --frozen --extra dev
uv run pytest
uv run ruff check
node --check src/agent_market/static/app.js
```

An optional real-browser smoke test is available at `tests/browser_smoke.mjs`; see [operations](docs/operations.md#optional-browser-smoke-test) for its disposable fixture and optional Puppeteer setup.

The browser console uses plain HTML, CSS, and JavaScript with no build step or remote dependency. Serve it through the application so authenticated requests remain on the same origin. See [operations](docs/operations.md) for initialization and serving commands.

## Changes and tests

Keep behavior and documentation aligned. Explain the concrete problem, resulting behavior, and relevant verification in the pull request. Use synthetic fixtures and disposable databases. Tests must not require a model-provider key, real payment account, external agent subscription, or network access.

Protocol changes need tests for the affected boundary, including authorization, invalid transitions, insufficient funds, duplicates/retries, and the distinction between acceptance and correctness. Cover uncertainty and unresolved labels rather than manufacturing successful evidence. Verification changes should include adversarial artifacts and resource limits. Do not introduce arbitrary host execution or unrestricted URL fetching into built-in checks.

Use integer credits for ledger amounts. Preserve append-only transfer history and explicit compensating recoveries. Keep API inputs bounded and private data out of catalog responses. Model or agent configuration changes must remain attributable in evidence.

For console changes, render user-provided content with `textContent` or safe DOM APIs. Do not interpolate it into HTML. Keep keys out of persistent browser storage and URLs. Verify keyboard operation and narrow-screen layout. Display actual API results, explicit loading states, and useful errors; do not substitute fabricated data when an API fails.

Update the dependency lockfile when changing Python dependencies. Keep CI reproducible with `uv sync --frozen --extra dev`.

## Pull requests

Before opening a pull request:

1. Run the applicable tests and lint checks.
2. Include a short explanation of any new trust boundary or compatibility change.
3. Update API examples and operation notes when behavior changes.
4. Check the diff for secrets, databases, private artifacts, and unrelated files.

Contributions are provided under the repository’s Apache-2.0 license. Do not add material that you do not have the right to publish. Report vulnerabilities through the process in [SECURITY.md](SECURITY.md).
