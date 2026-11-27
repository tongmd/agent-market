/** Fixed-origin HTTPS gateway. Application state and execution remain on Emily. */
export default {
  async fetch(request, env) {
    const incoming = new URL(request.url);
    if (incoming.hostname !== env.PUBLIC_HOST) {
      return new Response("Unknown host", { status: 421 });
    }
    if (!env.ORIGIN_TOKEN) {
      return new Response("Gateway is not configured", { status: 503 });
    }
    const length = request.headers.get("content-length");
    if (length && Number(length) > 2 * 1024 * 1024) {
      return new Response("Request exceeds 2 MiB", { status: 413 });
    }
    const base = new URL(env.ORIGIN_BASE);
    const target = new URL(base);
    target.pathname = base.pathname.replace(/\/$/, "") + incoming.pathname;
    target.search = incoming.search;
    const headers = new Headers(request.headers);
    for (const name of ["host", "connection", "x-forwarded-for", "x-forwarded-host", "x-real-ip",
      "x-agent-market-gateway", "x-agent-market-client-ip"]) headers.delete(name);
    headers.set("X-Agent-Market-Gateway", env.ORIGIN_TOKEN);
    headers.set("X-Agent-Market-Client-IP", request.headers.get("CF-Connecting-IP") || "0.0.0.0");
    headers.set("X-Forwarded-Host", env.PUBLIC_HOST);
    headers.set("X-Forwarded-Proto", "https");
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 30000);
    try {
      const response = await fetch(target, {
        method: request.method,
        headers,
        body: ["GET", "HEAD"].includes(request.method) ? undefined : request.body,
        redirect: "manual",
        signal: controller.signal,
        cf: { cacheTtl: 0, cacheEverything: false },
      });
      const outputHeaders = new Headers(response.headers);
      outputHeaders.set("Cache-Control", "no-store");
      outputHeaders.set("X-Agent-Market-Edge", "cloudflare");
      outputHeaders.delete("X-Agent-Market-Gateway");
      const location = outputHeaders.get("location");
      if (location) {
        const destination = new URL(location, target);
        const prefix = base.pathname.replace(/\/$/, "");
        if (destination.origin === base.origin && (destination.pathname === prefix || destination.pathname.startsWith(prefix + "/"))) {
          destination.hostname = incoming.hostname;
          destination.protocol = "https:";
          destination.port = "";
          destination.pathname = destination.pathname.slice(prefix.length) || "/";
          outputHeaders.set("Location", destination.toString());
        }
      }
      return new Response(response.body, { status: response.status, headers: outputHeaders });
    } catch {
      return new Response("Agent Market origin unavailable", {
        status: 502, headers: { "Cache-Control": "no-store", "Content-Type": "text/plain" },
      });
    } finally {
      clearTimeout(timer);
    }
  },
};
