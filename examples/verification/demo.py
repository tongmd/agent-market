"""Run frozen JSON artifacts locally, then replay a fabricated verifier report.

    uv run python examples/verification/demo.py

No submitted code is executed. No URL or model API is contacted.
"""

import copy
import json
from pathlib import Path

from agent_market.audits import audit_report
from agent_market.verification import run_checks


def main():
    directory = Path(__file__).parent
    policy = json.loads((directory / "webhook_policy.json").read_text())
    artifacts = {}
    reports = {}
    for label in ("accepted", "rejected"):
        artifacts[label] = json.loads((directory / f"webhook_{label}.json").read_text())
        reports[label] = run_checks(artifacts[label], policy)
        print(json.dumps({"example": label, "report": reports[label]}, indent=2))
    forged = copy.deepcopy(reports["rejected"])
    forged["checks"][1]["status"] = "pass"
    forged["checks"][1]["evidence"] = {"fabricated": "all checks passed"}
    forged["decision"] = "accept"
    print(
        json.dumps(
            {
                "example": "forged-report",
                "audit": audit_report(
                    artifacts["rejected"],
                    policy,
                    forged,
                ),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
