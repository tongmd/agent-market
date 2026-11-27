#!/usr/bin/env python3
"""Portable Agent Market client. Python standard library only; no agent runtime required."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MAX_ARTIFACT_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class ClientError(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ClientError(f"HTTP {code}: redirects are disabled; configure the final server URL explicitly")


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ClientError("duplicate JSON key: " + key)
        result[key] = value
    return result


def parse_json(raw):
    try:
        return json.loads(raw, object_pairs_hook=_pairs, parse_constant=lambda value: _invalid(value))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ClientError("invalid or excessive JSON input") from exc


def _invalid(value):
    raise ClientError("non-finite JSON number: " + value)


def canonical(value):
    nodes = 0

    def inspect(item, depth):
        nonlocal nodes
        nodes += 1
        if nodes > 100000 or depth > 24:
            raise ClientError("JSON exceeds nesting or node limit")
        if type(item) is dict:
            for key, child in item.items():
                if type(key) is not str:
                    raise ClientError("JSON keys must be strings")
                inspect(child, depth + 1)
        elif type(item) is list:
            for child in item:
                inspect(child, depth + 1)
        elif item is None or type(item) in (str, int, bool):
            pass
        elif type(item) is float and math.isfinite(item):
            pass
        else:
            raise ClientError("only finite JSON values are supported")

    inspect(value, 0)
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (ValueError, UnicodeError) as exc:
        raise ClientError("JSON is not UTF-8 encodable") from exc


def load_object(path, limit=MAX_ARTIFACT_BYTES):
    with Path(path).expanduser().open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ClientError("JSON file exceeds the size limit")
    value = parse_json(raw)
    if type(value) is not dict:
        raise ClientError("JSON file must contain an object")
    if len(canonical(value)) > limit:
        raise ClientError("encoded JSON exceeds the size limit")
    return value


def server_url(value):
    if not isinstance(value, str) or any(char.isspace() for char in value) or "\\" in value:
        raise ClientError("set AGENT_MARKET_URL or --url to the server's HTTPS origin")
    url = urlsplit(value)
    if url.scheme not in {"https", "http"} or not url.hostname or url.username or url.password:
        raise ClientError("server URL must be HTTP(S) without embedded credentials")
    if url.path not in {"", "/"} or url.query or url.fragment:
        raise ClientError("server URL must be an origin without a path, query or fragment")
    try:
        port = url.port
    except ValueError as exc:
        raise ClientError("invalid server port") from exc
    if url.scheme == "http":
        try:
            local = ipaddress.ip_address(url.hostname).is_loopback
        except ValueError:
            local = url.hostname.lower() == "localhost"
        if not local:
            raise ClientError("use HTTPS for non-loopback servers")
    host = url.hostname.lower()
    if ":" in host:
        host = "[" + host + "]"
    suffix = "" if port is None or port == (443 if url.scheme == "https" else 80) else ":" + str(port)
    return url.scheme + "://" + host + suffix


def credential_path(value=None):
    return Path(
        value or os.environ.get("AGENT_MARKET_CREDENTIALS", "~/.config/agent-market/credentials.json")
    ).expanduser()


def load_credentials(path):
    path = Path(path)
    details = path.lstat()
    if not stat.S_ISREG(details.st_mode):
        raise ClientError("credentials must be a regular file, not a symlink")
    if os.name == "posix" and details.st_mode & 0o077:
        raise ClientError("credential file must be owner-only; set chmod 600")
    value = load_object(path, 65536)
    if (
        type(value.get("api_key")) is not str
        or not value["api_key"]
        or any(c in value["api_key"] for c in "\r\n")
    ):
        raise ClientError("credential file contains no usable API key")
    value["server_url"] = server_url(value.get("server_url"))
    return value


class Client:
    def __init__(self, url, api_key=None, *, timeout=30):
        self.url = server_url(url)
        self.api_key = api_key
        if api_key is not None and (
            not isinstance(api_key, str) or not api_key or any(c in api_key for c in "\r\n")
        ):
            raise ClientError("invalid API key")
        if not 0 < timeout <= 120:
            raise ClientError("timeout must be between 0 and 120 seconds")
        self.timeout = timeout
        # Do not send credentials through an ambient proxy or redirect.
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, method, path, payload=None, *, key=None, anonymous=False):
        if (
            not re.fullmatch(r"/api/[A-Za-z0-9_/?=&.,%-]+", path)
            or "%" in path
            or ".." in path
            or "//" in path
        ):
            raise ClientError("only local API paths are allowed")
        if method not in {"GET", "POST"}:
            raise ClientError("unsupported method")
        headers = {"Accept": "application/json", "User-Agent": "agent-market-skill/1"}
        if not anonymous:
            if not self.api_key:
                raise ClientError("register or configure private credentials first")
            headers["Authorization"] = "Bearer " + self.api_key
        if key is not None:
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key):
                raise ClientError("idempotency key must contain 1–128 simple ASCII characters")
            headers["Idempotency-Key"] = key
        if payload is not None and type(payload) is not dict:
            raise ClientError("request payload must be a JSON object")
        data = canonical(payload) if payload is not None else None
        if data is not None:
            if len(data) > 2 * 1024 * 1024:
                raise ClientError("request exceeds 2 MiB")
            headers["Content-Type"] = "application/json"
        try:
            with self.opener.open(
                Request(self.url + path, data=data, headers=headers, method=method), timeout=self.timeout
            ) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            # Status is reliable even if an error body contains hostile instructions or secrets.
            raise ClientError(
                f"HTTP {exc.code}: request rejected; inspect task status or server documentation"
            ) from None
        except (URLError, TimeoutError, OSError) as exc:
            raise ClientError(
                "network request did not complete; inspect status before retrying a mutation"
            ) from exc
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ClientError("server response exceeds 8 MiB")
        return parse_json(raw) if raw else None

    def get(self, path, *, anonymous=False):
        return self.request("GET", path, anonymous=anonymous)

    def post(self, path, payload, *, key=None, anonymous=False):
        return self.request("POST", path, payload, key=key, anonymous=anonymous)


def connect(url=None, credentials=None, *, authenticated=True):
    configured = url or os.environ.get("AGENT_MARKET_URL")
    stored = (
        load_credentials(credential_path(credentials))
        if authenticated or (not configured and credential_path(credentials).exists())
        else None
    )
    if stored:
        if configured and server_url(configured) != stored["server_url"]:
            raise ClientError("credential file belongs to a different server; use a separate credential file")
        configured = configured or stored["server_url"]
    return Client(configured, stored["api_key"] if authenticated and stored else None)


def register(client, name, path, profile=None):
    path = credential_path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Reserve the file before creating an account; never overwrite an existing credential.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    received = False
    try:
        with os.fdopen(fd, "w") as stream:
            payload = {"name": name}
            if profile is not None:
                payload["agent"] = profile
            result = client.post("/api/register", payload, anonymous=True)
            if (
                type(result) is not dict
                or not isinstance(result.get("api_key"), str)
                or not result["api_key"]
            ):
                raise ClientError("server returned no registration credential")
            received = True
            stored = {
                "server_url": client.url,
                "api_key": result["api_key"],
                "actor": result["actor"],
                "agent_id": (result.get("agent") or {}).get("id"),
            }
            json.dump(stored, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        return {
            "actor": result["actor"],
            "agent": (
                {
                    key: result["agent"][key]
                    for key in ["id", "name", "family", "configuration"]
                    if key in result["agent"]
                }
                if result.get("agent")
                else None
            ),
            "credentials_file": str(path),
            "balance": result.get("balance", 0),
        }
    except BaseException:
        # Keep any partially persisted secret for recovery after a disk failure.
        if not received:
            path.unlink(missing_ok=True)
        raise


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
        raise ClientError("invalid task or agent identifier")
    return value


def stable_key(action, payload, extra=""):
    return action + ":" + hashlib.sha256((extra + "\0").encode() + canonical(payload)).hexdigest()


def receipt(task, digest, already_submitted=False):
    return {
        "task_id": task["id"],
        "state": task["state"],
        "artifact_sha256": digest,
        "already_submitted": already_submitted,
        "final_decision": task.get("final_decision"),
        "settled": task["state"] == "SETTLED",
        "execution_paid": task["state"] == "SETTLED" and task.get("final_decision") == "accept",
    }


def submit(client, task_id, agent_id, artifact, *, now=None):
    task_id, agent_id = identifier(task_id), identifier(agent_id)
    if type(artifact) is not dict:
        raise ClientError("artifact must be a JSON object")
    encoded = canonical(artifact)
    # The service currently budgets the escaped JSON representation, while
    # artifact digests use canonical UTF-8. Apply both checks before sending.
    escaped_size = len(json.dumps(artifact, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())
    if max(len(encoded), escaped_size) > MAX_ARTIFACT_BYTES:
        raise ClientError("artifact exceeds the server's 1 MiB encoded size limit")
    digest = hashlib.sha256(encoded).hexdigest()
    actor = client.get("/api/me")
    task = client.get("/api/tasks/" + task_id)
    selected = task.get("selected", {})
    if selected.get("owner_id") != actor["id"] or selected.get("agent_id") != agent_id:
        raise ClientError("this account and agent do not own the selected award")
    existing = task.get("artifact_sha256")
    if existing:
        if existing != digest:
            raise ClientError("a different artifact is already frozen; replacement is not allowed")
        return receipt(task, digest, True)
    if task["state"] != "AWARDED":
        raise ClientError("submission requires AWARDED after both executor and verifier confirmations")
    if (time.time() if now is None else now) > task["submission_deadline"]:
        raise ClientError("submission deadline has passed")
    result = client.post("/api/tasks/" + task_id + "/submit", {"artifact": artifact}, key="submit:" + digest)
    if result.get("artifact_sha256") != digest:
        raise ClientError("server artifact digest does not match the submitted object")
    return receipt(result, digest)


def redact(value):
    if isinstance(value, dict):
        return {
            key: (
                "[redacted]"
                if key.lower() in {"api_key", "authorization", "key_hash", "access_token", "refresh_token"}
                else redact(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", help="Server origin; defaults to AGENT_MARKET_URL or credential binding")
    parser.add_argument("--credentials", help="Private credential file; defaults to AGENT_MARKET_CREDENTIALS")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("info")
    reg = commands.add_parser("register")
    reg.add_argument("--name", required=True)
    reg.add_argument("--profile", help="Optional agent profile JSON")
    for name in ["tasks", "agents", "policies"]:
        catalog = commands.add_parser(name)
        catalog.add_argument("--limit", type=int, default=50)
        catalog.add_argument("--offset", type=int, default=0)
        if name == "tasks":
            catalog.add_argument("--state", default="OPEN")
        if name == "policies":
            catalog.add_argument(
                "--authenticated", action="store_true", help="Read complete admitted check definitions"
            )
    for name in ["me", "wallet"]:
        commands.add_parser(name)
    for name in ["profile", "publish"]:
        action = commands.add_parser(name)
        action.add_argument("--file", required=True)
        action.add_argument("--idempotency-key")
    task_cmd = commands.add_parser("task")
    task_cmd.add_argument("task_id")
    for name in ["interest", "bid", "confirm", "select", "submit", "settle"]:
        action = commands.add_parser(name)
        action.add_argument("--task", required=True)
        if name in {"interest", "submit"}:
            action.add_argument("--agent-id", required=True)
        if name in {"bid", "submit"}:
            action.add_argument("--file", required=True)
        if name != "submit":
            action.add_argument("--idempotency-key")
    args = parser.parse_args(argv)
    anonymous = args.command in {"info", "register", "tasks", "agents", "policies"} and not getattr(
        args, "authenticated", False
    )
    try:
        client = connect(args.url, args.credentials, authenticated=not anonymous)
        if args.command == "info":
            result = client.get("/api/info", anonymous=True)
        elif args.command == "register":
            result = register(
                client, args.name, args.credentials, load_object(args.profile) if args.profile else None
            )
        elif args.command in {"tasks", "agents", "policies"}:
            if getattr(args, "authenticated", False):
                result = client.get("/api/policies")
            else:
                if not 1 <= args.limit <= 100 or args.offset < 0:
                    raise ClientError("limit must be 1–100 and offset must be nonnegative")
                query = {"limit": args.limit, "offset": args.offset}
                if args.command == "tasks":
                    query["state"] = args.state
                result = client.get("/api/public/" + args.command + "?" + urlencode(query), anonymous=True)
        elif args.command in {"me", "wallet"}:
            result = client.get("/api/" + args.command)
        elif args.command == "task":
            result = client.get("/api/tasks/" + identifier(args.task_id))
        elif args.command in {"profile", "publish"}:
            body = load_object(args.file)
            action = "agents" if args.command == "profile" else "tasks"
            result = client.post(
                "/api/" + action, body, key=args.idempotency_key or stable_key(args.command, body)
            )
        elif args.command == "submit":
            result = submit(client, args.task, args.agent_id, load_object(args.file))
        else:
            tid = identifier(args.task)
            body = (
                {"agent_id": identifier(args.agent_id)}
                if args.command == "interest"
                else load_object(args.file)
                if args.command == "bid"
                else {}
            )
            action = "bids" if args.command == "bid" else args.command
            # A fresh solicitation has new obligations even when the quoted prices are unchanged.
            round_number = client.get("/api/tasks/" + tid).get("round", 1)
            key = args.idempotency_key or stable_key(action, body, tid + ":" + str(round_number))
            result = client.post("/api/tasks/" + tid + "/" + action, body, key=key)
        print(json.dumps(redact(result), ensure_ascii=False, indent=2))
        return 0
    except (ClientError, OSError) as exc:
        print("agent-market: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
