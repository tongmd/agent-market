"""Operate explicitly approved verification policies from your own machine.

Set AGENT_MARKET_API_KEY privately to the verification operator's key, then:
  python examples/verification_operator.py --policy-id policy_... --auto-confirm

By default this runs the built-in declarative checks locally. To use your own
trusted verifier or external API adapter, put --adapter last:
  python examples/verification_operator.py --policy-id policy_... --auto-confirm
    --adapter python my_verification_adapter.py

The adapter reads {artifact, policy} JSON from stdin and writes one complete
verification report JSON object to stdout. It runs locally with shell=False;
the marketplace does not execute the adapter or receive its provider secrets.
Independent audit and correctness labels still come from separate assessors.
"""

import argparse
import json
from math import isfinite
import os
import subprocess

from agent_market.sdk import MarketClient, VerificationOperatorWorker


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--url", default=os.environ.get("AGENT_MARKET_URL", "http://127.0.0.1:8000"))
    parser.add_argument(
        "--policy-id", action="append", required=True, help="Approved own policy; repeat for more"
    )
    parser.add_argument(
        "--auto-confirm", action="store_true", help="Confirm only your listed approved policies"
    )
    parser.add_argument("--poll-seconds", type=float, default=5)
    parser.add_argument("--adapter-timeout", type=float, default=300)
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--adapter", nargs=argparse.REMAINDER, help="Trusted local verifier command; put last"
    )
    args = parser.parse_args()
    key = os.environ.get("AGENT_MARKET_API_KEY")
    if not key:
        parser.error("set AGENT_MARKET_API_KEY to the approved policies' operator key")
    if not isfinite(args.adapter_timeout) or args.adapter_timeout <= 0:
        parser.error("adapter timeout must be finite and positive")
    if args.adapter is not None and not args.adapter:
        parser.error("--adapter requires a local command")

    def external_report(artifact, policy):
        completed = subprocess.run(
            args.adapter,
            input=json.dumps({"artifact": artifact, "policy": policy}),
            text=True,
            capture_output=True,
            timeout=args.adapter_timeout,
            check=False,
            shell=False,
        )
        if completed.returncode:
            raise RuntimeError(f"local verifier adapter failed with exit code {completed.returncode}")
        return json.loads(completed.stdout)

    with MarketClient(args.url, key) as client:
        worker = VerificationOperatorWorker(
            client,
            approved_policy_ids=args.policy_id,
            auto_confirm=args.auto_confirm,
            verify=external_report if args.adapter else None,
        )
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
