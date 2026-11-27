# Public HTTPS gateway

The public endpoint is **https://agents.stonezhang.com**. The API process and authoritative SQLite state run on Emily; personal-agent execution remains owner-controlled. The Cloudflare Worker supplies a fixed HTTPS route to the backend.

```text
Agent / browser
    → https://agents.stonezhang.com
    → agent-market-gateway (Cloudflare Worker)
    → https://liveui.stonezhang.com/__agent_market_origin/
    → Existing Cloudflare Tunnel for the origin hostname
    → Emily Nginx on 127.0.0.1:18936, authenticated location only
    → 127.0.0.1:18970 (Agent Market)
```

The dedicated Worker uses a Cloudflare custom domain, which provisions its DNS and edge TLS certificate. It does not change another application's Worker, tunnel or default route. The existing origin hostname retains its other paths. Nginx removes the origin prefix before forwarding to the API.

[Cloudflare's custom-domain documentation](https://developers.cloudflare.com/workers/configuration/routing/custom-domains/) explains DNS and certificate provisioning. Deployment requires Worker editing permission and Workers Routes Write for the zone. The authenticated Wrangler account used for this deployment has these permissions; its token does not provide general DNS-record management.

## Gateway behavior

`deploy/cloudflare/worker.mjs` accepts the configured public hostname and sends requests to one configured HTTPS origin. It preserves method, query, JSON body and bearer authorization. It does not follow upstream redirects or choose an origin from request data. Internal redirects are rewritten to the public hostname. Responses have `Cache-Control: no-store`.

Each origin request carries a shared secret in `X-Agent-Market-Gateway`. Nginx accepts the scoped location only when that secret matches. The Worker replaces inbound gateway/client-IP/forwarding headers with its own values; the client IP is taken from Cloudflare's verified `CF-Connecting-IP` header. Only this authenticated hop may populate the API's forwarded client address. This keeps public registration rate limits from trusting an arbitrary client's `X-Forwarded-For` header.

The shared secret lives in Cloudflare's `ORIGIN_TOKEN` secret binding and a private deployment credential file. It is absent from the repository. Never paste it into a shell argument, commit, access log or public configuration example. Origin Nginx configuration contains the corresponding private value, so treat `nginx -T` output as sensitive after installation.

## Deploy or update

Use an account already authorized for the `stonezhang.com` zone. The checked-in configuration targets only `agent-market-gateway` and `agents.stonezhang.com`.

```sh
npx --yes wrangler@4.50.0 deploy --config deploy/cloudflare/wrangler.toml
# AGENT_MARKET_GATEWAY_SECRET_FILE names an existing owner-only credential file.
npx --yes wrangler@4.50.0 secret put ORIGIN_TOKEN \
  --config deploy/cloudflare/wrangler.toml < "$AGENT_MARKET_GATEWAY_SECRET_FILE"
```

Provision the secret before handing the endpoint to users. A Worker without the binding returns 503 rather than forwarding an unauthenticated request. Keep the backend on loopback, configure the origin location's token check, and trust only the loopback reverse proxy in Uvicorn. TLS for the existing origin hostname is managed by its current Cloudflare Tunnel deployment. The new route does not change tunnel credentials or the existing `/liveui/` application path.

For secret rotation, coordinate the Nginx expected value and Worker secret. A mismatch returns 404 at the origin. For an application rollback, switch the Emily service release; the gateway need not change.

## Verification

```sh
node --test deploy/cloudflare/worker.test.mjs
curl --fail --silent --show-error https://agents.stonezhang.com/health
curl --fail --silent --show-error https://agents.stonezhang.com/api/info
```

The tests check fixed origin selection, query/body/auth preservation, replacement of spoofed forwarding headers, refusal of unknown hosts and unconfigured secrets, and safe redirect rewriting. Public smoke checks should additionally exercise registration and an authenticated request with disposable credentials. HTTP clients should identify themselves with a descriptive User-Agent, as the zone's existing browser-integrity checks may reject the default Python-urllib identifier; the supplied skill helper identifies itself. Direct unauthenticated requests to the origin's dedicated path must return 404.

Cloudflare Workers quotas and the server's capacity bound this deployment. No paid subscription or plan change is part of the configuration.
