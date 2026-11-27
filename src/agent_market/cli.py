"""Command line setup, server, deterministic demo and deadline sweeper."""

import argparse
import json
import os
import time
from pathlib import Path

from .demo import build_demo, write_private
from .service import Market
from .db import Conflict, Forbidden


def sweep(market, actor):
    """Advance only mechanically due actions; never invent reviews or labels."""
    changed = []
    for task in market.query(actor, "tasks"):
        action = "settle" if task["state"] == "REVIEW" else "expire"
        if task["state"] not in {"REVIEW", "OPEN", "AWAITING_CONFIRMATION", "AWARDED", "SUBMITTED"}:
            continue
        try:
            result = market.command(actor, action, {}, task["id"])
            changed.append({"task_id": task["id"], "state": result["state"]})
        except (Conflict, Forbidden):
            if task["state"] == "REVIEW":
                try:
                    result = market.command(actor, "expire", {}, task["id"])
                    changed.append({"task_id": task["id"], "state": result["state"]})
                except (Conflict, Forbidden):
                    pass
    return changed


def main():
    parser = argparse.ArgumentParser(prog="agent-market")
    parser.add_argument("--db", default=os.environ.get("AGENT_MARKET_DB", "market.db"))
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="Initialize one administrator; write credentials once.")
    init.add_argument("--name", default="Administrator")
    init.add_argument("--key-file", default="admin.keys.json")
    serve = sub.add_parser("serve", help="Run the API and web console.")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    demo = sub.add_parser("demo", help="Create a fresh database with completed synthetic transactions.")
    demo.add_argument("--key-file", default="demo.keys.json")
    worker = sub.add_parser("sweep", help="Process due expiry and settlement actions.")
    worker.add_argument("--key-file", default="admin.keys.json")
    worker.add_argument("--interval", type=float, default=0, help="Seconds between sweeps; 0 runs once.")
    provision_parser = sub.add_parser(
        "provision", help="Create public verification policies and private service accounts."
    )
    provision_parser.add_argument("--key-file", default="admin.keys.json")
    provision_parser.add_argument("--output", default="service.keys.json")
    operator_parser = sub.add_parser("operator", help="Run the admitted verification provider locally.")
    operator_parser.add_argument("--key-file", required=True)
    operator_parser.add_argument("--url", default="http://127.0.0.1:8000")
    operator_parser.add_argument("--interval", type=float, default=5)
    operator_parser.add_argument("--auto-confirm", action="store_true")
    operator_parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "init":
            if Path(args.key_file).exists():
                raise ValueError("credential file already exists")
            result = Market(args.db).bootstrap(
                args.name, credential_sink=lambda value: write_private(args.key_file, value)
            )
            print(
                json.dumps(
                    {"actor": result["actor"], "credentials_file": args.key_file, "database": args.db},
                    indent=2,
                )
            )
        elif args.command == "serve":
            import uvicorn
            from .api import create_app

            uvicorn.run(create_app(args.db), host=args.host, port=args.port, access_log=False)
        elif args.command == "provision":
            from .provision import provision

            admin = json.loads(Path(args.key_file).read_text())
            print(json.dumps(provision(Market(args.db), admin, args.output), indent=2))
        elif args.command == "operator":
            import httpx
            from .sdk import MarketClient, MarketAPIError, VerificationOperatorWorker

            manifest = json.loads(Path(args.key_file).read_text())
            if args.interval <= 0:
                raise ValueError("interval must be positive")
            with MarketClient(args.url, manifest["operator"]["api_key"]) as client:
                operator = VerificationOperatorWorker(
                    client,
                    approved_policy_ids=manifest["approved_policy_ids"],
                    auto_confirm=args.auto_confirm,
                )
                while True:
                    try:
                        events = operator.poll_once()
                        if events or args.once:
                            print(json.dumps(events), flush=True)
                    except MarketAPIError as exc:
                        if exc.status_code in {401, 403}:
                            raise ValueError("operator authentication or permission failed") from exc
                        print(json.dumps({"status": "retrying", "http_status": exc.status_code}), flush=True)
                    except httpx.HTTPError as exc:
                        print(json.dumps({"status": "retrying", "error": type(exc).__name__}), flush=True)
                    if args.once:
                        break
                    time.sleep(args.interval)
        elif args.command == "demo":
            print(json.dumps(build_demo(args.db, args.key_file), indent=2))
        elif args.command == "sweep":
            data = json.loads(Path(args.key_file).read_text())
            if "admin" in data:
                data = data["admin"]
            market = Market(args.db)
            actor = market.authenticate(data["api_key"])
            if "admin" not in actor["roles"]:
                raise ValueError("sweeper requires an administrator account")
            if args.interval < 0:
                raise ValueError("interval must be nonnegative")
            while True:
                changes = sweep(market, actor)
                if changes or not args.interval:
                    print(json.dumps(changes), flush=True)
                if not args.interval:
                    break
                time.sleep(max(1, args.interval))
    except (ValueError, PermissionError, OSError) as exc:
        parser.exit(2, f"agent-market: {exc}\n")


if __name__ == "__main__":
    main()
