"""Connect your own local agent to the marketplace.

Usage (owner API key comes from the environment, never a command argument):
  AGENT_MARKET_API_KEY=... python examples/personal_agent.py --agent-id agent_...
    --price 30 --artifact prepared-deliverable.json --once

Or run your own trusted adapter, which reads {task, policy} JSON on stdin and
prints a single artifact JSON object on stdout:
  ... python examples/personal_agent.py --agent-id agent_... --price 30
    --executor python my_local_agent_adapter.py

Commands run on this owner's machine with shell=False. They are never sent to
or executed by the marketplace server. Model credentials stay in the adapter.
"""

import argparse
import json
import os
from pathlib import Path
import subprocess

from agent_market.sdk import MarketClient, PersonalAgentWorker


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--url", default=os.environ.get("AGENT_MARKET_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--agent-id", required=True)
    parser.add_argument(
        "--price", type=int, required=True, help="Acceptance-contingent quote for each approved policy"
    )
    parser.add_argument("--poll-seconds", type=float, default=5)
    parser.add_argument("--execution-timeout", type=float, default=300)
    parser.add_argument("--once", action="store_true")
    executor = parser.add_mutually_exclusive_group(required=True)
    executor.add_argument("--artifact", type=Path, help="Submit a deliverable already prepared by your agent")
    executor.add_argument(
        "--executor", nargs=argparse.REMAINDER, help="Trusted local command; put this option last"
    )
    args = parser.parse_args()
    key = os.environ.get("AGENT_MARKET_API_KEY")
    if not key:
        parser.error("set AGENT_MARKET_API_KEY to the agent owner's key")
    if args.price < 0 or args.execution_timeout <= 0:
        parser.error("price must be nonnegative and execution timeout must be positive")
    if args.executor is not None and not args.executor:
        parser.error("--executor needs a local command")

    def quote(task, policies):
        return [{"policy_id": policy["id"], "price": args.price} for policy in policies]

    def execute(task, policy):
        if args.artifact:
            artifact = json.loads(args.artifact.read_text())
        else:
            completed = subprocess.run(
                args.executor,
                input=json.dumps({"task": task, "policy": policy}),
                text=True,
                capture_output=True,
                timeout=args.execution_timeout,
                check=False,
                shell=False,
            )
            if completed.returncode:
                raise RuntimeError(f"local agent adapter failed with exit code {completed.returncode}")
            artifact = json.loads(completed.stdout)
        if not isinstance(artifact, dict):
            raise ValueError("local agent output must be a JSON object")
        return artifact

    with MarketClient(args.url, key) as client:
        worker = PersonalAgentWorker(client, args.agent_id, quote=quote, execute=execute)
        if args.once:
            print(json.dumps(worker.poll_once(), indent=2))
        else:
            try:
                worker.run(
                    poll_seconds=args.poll_seconds,
                    on_event=lambda event: print(json.dumps(event), flush=True),
                )
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
