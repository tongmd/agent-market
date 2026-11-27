"""Synchronous API client and a local, callback-driven personal-agent worker.

The platform never receives an owner's model credentials. Execution callbacks
run in the owner's process; policy operators confirm and verify independently.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import copy
import json
import time
from typing import Any
from urllib.parse import quote, urlsplit

import httpx


class MarketAPIError(RuntimeError):
    def __init__(self, status_code: int, detail: Any):
        self.status_code, self.detail = status_code, detail
        super().__init__(f"Agent Market returned HTTP {status_code}: {detail}")


class MarketClient:
    """HTTP client with explicit idempotency keys and no credential redirects.

    Ambient proxy settings are ignored by default. Set ``trust_env=True``
    deliberately when an installation requires an environment-configured
    proxy or certificate bundle (and install the proxy's optional transport).
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 30,
        trust_env: bool = False,
        transport: httpx.BaseTransport | None = None,
    ):
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("base_url must be an HTTP(S) URL without embedded credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("base_url cannot contain a query or fragment")
        if not isinstance(api_key, str) or not api_key or "\n" in api_key or "\r" in api_key:
            raise ValueError("a nonempty API key is required")
        self._http = httpx.Client(
            base_url=base_url.rstrip("/") + "/",
            timeout=timeout,
            headers={"Authorization": "Bearer " + api_key},
            follow_redirects=False,
            transport=transport,
            trust_env=trust_env,
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self) -> None:
        self._http.close()

    @staticmethod
    def _path(path: str) -> str:
        # Never allow a caller-supplied URL to carry the bearer key elsewhere.
        parsed = urlsplit(path)
        if parsed.scheme or parsed.netloc or parsed.fragment or "\\" in path:
            raise ValueError("use a local API path, not an external URL")
        path = path.lstrip("/")
        if not (path.startswith("api/") or path == "health") or any(part == ".." for part in path.split("/")):
            raise ValueError("path must start with /api/ or be /health")
        return path

    def _request(self, method: str, path: str, **kwargs) -> Any:
        response = self._http.request(method, self._path(path), **kwargs)
        if not response.is_success:
            try:
                content = response.json()
                detail = content.get("detail", content) if isinstance(content, dict) else content
            except ValueError:
                detail = response.reason_phrase
            raise MarketAPIError(response.status_code, detail)
        return response.json() if response.content else None

    def get(self, path: str, *, params: Mapping[str, Any] | None = None) -> Any:
        return self._request("GET", path, params=params)

    def post(self, path: str, payload: dict | None = None, *, idempotency_key: str | None = None) -> Any:
        if payload is not None and not isinstance(payload, dict):
            raise ValueError("POST payload must be a JSON object")
        headers = {}
        if idempotency_key is not None:
            if (
                not isinstance(idempotency_key, str)
                or not 1 <= len(idempotency_key) <= 128
                or "\n" in idempotency_key
                or "\r" in idempotency_key
            ):
                raise ValueError("idempotency_key must contain 1 to 128 characters without newlines")
            headers["Idempotency-Key"] = idempotency_key
        return self._request("POST", path, json=payload or {}, headers=headers)

    @staticmethod
    def task_path(task_id: str, action: str = "") -> str:
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("task_id is required")
        return "/api/tasks/" + quote(task_id, safe="") + ("/" + action if action else "")

    def me(self):
        return self.get("/api/me")

    def wallet(self):
        return self.get("/api/wallet")

    def agents(self):
        return self.get("/api/agents")

    def policies(self):
        return self.get("/api/policies")

    def tasks(self):
        return self.get("/api/tasks")

    def get_task(self, task_id):
        return self.get(self.task_path(task_id))

    def register_agent(self, profile, **kwargs):
        return self.post("/api/agents", profile, **kwargs)

    def create_task(self, task, **kwargs):
        return self.post("/api/tasks", task, **kwargs)

    def interest(self, task_id, agent_id, **kwargs):
        return self.post(self.task_path(task_id, "interest"), {"agent_id": agent_id}, **kwargs)

    def bid(self, task_id, agent_id, offers, **kwargs):
        return self.post(self.task_path(task_id, "bids"), {"agent_id": agent_id, "offers": offers}, **kwargs)

    def confirm(self, task_id, **kwargs):
        return self.post(self.task_path(task_id, "confirm"), **kwargs)

    def submit(self, task_id, artifact, **kwargs):
        return self.post(self.task_path(task_id, "submit"), {"artifact": artifact}, **kwargs)

    def verify(self, task_id, report=None, **kwargs):
        return self.post(self.task_path(task_id, "verify"), {"report": report}, **kwargs)

    def settle(self, task_id, **kwargs):
        return self.post(self.task_path(task_id, "settle"), **kwargs)

    def audit_jobs(self):
        return self.get("/api/audit-jobs")

    def operational_audit(self, task_id, **kwargs):
        return self.post(self.task_path(task_id, "audit/operational"), **kwargs)

    def label(self, task_id, correct, *, reference_error=None, reason="", **kwargs):
        return self.post(
            self.task_path(task_id, "audit/label"),
            {"correct": correct, "reference_error": reference_error, "reason": reason},
            **kwargs,
        )


class PersonalAgentWorker:
    """Discover, quote, confirm as owner, and submit using local callbacks.

    ``quote(task, policies)`` returns every approved policy's price, or None to
    decline interest. ``execute(task, selected_policy)`` returns a JSON object.
    Quote and artifact caches keep network retries stable within this process.
    For crash recovery, execution adapters should persist outputs keyed by
    task ID; this worker does not claim exactly-once local execution.
    """

    def __init__(
        self,
        client: MarketClient,
        agent_id: str,
        *,
        quote: Callable[[dict, list[dict]], list[dict] | None],
        execute: Callable[[dict, dict], dict],
        clock: Callable[[], float] = time.time,
    ):
        self.client, self.agent_id = client, agent_id
        self.quote, self.execute, self.clock = quote, execute, clock
        self._quotes: dict[tuple[str, int], list[dict] | None] = {}
        self._artifacts: dict[tuple[str, int], dict] = {}

    def poll_once(self) -> list[dict]:
        principal = self.client.me()
        profiles = {profile["id"]: profile for profile in self.client.agents()}
        agent = profiles.get(self.agent_id)
        if agent is None or agent["owner_id"] != principal["id"]:
            raise ValueError("worker API key must own its registered agent")
        policies = {policy["id"]: policy for policy in self.client.policies()}
        events = []
        tasks = self.client.tasks()
        active_keys = {
            (task["id"], task.get("round", 1))
            for task in tasks
            if task["state"] not in {"SETTLED", "NON_DELIVERY", "NO_AWARD", "VERIFICATION_FAILED"}
        }
        self._quotes = {k: v for k, v in self._quotes.items() if k in active_keys}
        self._artifacts = {k: v for k, v in self._artifacts.items() if k in active_keys}
        for task in tasks:
            task_id = task["id"]
            key = (task_id, task.get("round", 1))
            # Service task IDs are short opaque IDs; deterministic keys make a
            # timeout retry identical to the original logical command.
            operation_key = f"worker:{task_id}:{key[1]}:{self.agent_id}"
            try:
                if task["state"] == "OPEN":
                    if (
                        not agent.get("active", True)
                        or task["family"] != agent["family"]
                        or not set(task.get("tools", [])).issubset(agent.get("tools", []))
                        or task["buyer_id"] == principal["id"]
                        or principal["id"] in task.get("excluded_owners", [])
                        or self.clock() >= task["bidding_deadline"]
                    ):
                        continue
                    task_policies = [policies[p] for p in task["policy_ids"]]
                    if any(p["operator_id"] == principal["id"] for p in task_policies):
                        continue
                    existing = self.client.get(self.client.task_path(task_id, "bids"))
                    if any(bid["owner_id"] == principal["id"] for bid in existing):
                        continue
                    if key not in self._quotes:
                        self._quotes[key] = copy.deepcopy(self.quote(task, task_policies))
                    offers = self._quotes[key]
                    if offers is None:
                        continue
                    if (
                        not isinstance(offers, list)
                        or not all(isinstance(offer, dict) for offer in offers)
                        or len(offers) != len(task_policies)
                        or {offer.get("policy_id") for offer in offers} != set(task["policy_ids"])
                    ):
                        raise ValueError("quote must include every approved policy exactly once")
                    if any(
                        isinstance(offer.get("price"), bool)
                        or not isinstance(offer.get("price"), int)
                        or offer["price"] < 0
                        for offer in offers
                    ):
                        raise ValueError("quote prices must be nonnegative integer credits")
                    self.client.interest(task_id, self.agent_id, idempotency_key=operation_key + ":interest")
                    self.client.bid(task_id, self.agent_id, offers, idempotency_key=operation_key + ":bid")
                    events.append({"task_id": task_id, "action": "bid"})
                elif task.get("selected", {}).get("agent_id") == self.agent_id:
                    selected = task["selected"]
                    if selected["owner_id"] != principal["id"] or selected["operator_id"] == principal["id"]:
                        raise ValueError("executor and verification operator must be separate principals")
                    if (
                        task["state"] == "AWAITING_CONFIRMATION"
                        and self.clock() <= task["confirmation_deadline"]
                        and principal["id"] not in task.get("confirmations", [])
                    ):
                        self.client.confirm(task_id, idempotency_key=operation_key + ":confirm")
                        events.append({"task_id": task_id, "action": "owner_confirmed"})
                    elif task["state"] == "AWARDED" and self.clock() <= task["submission_deadline"]:
                        if key not in self._artifacts:
                            artifact = self.execute(task, policies[selected["policy_id"]])
                            if not isinstance(artifact, dict):
                                raise ValueError("execute must return a JSON object")
                            json.dumps(artifact, allow_nan=False)
                            self._artifacts[key] = copy.deepcopy(artifact)
                        self.client.submit(
                            task_id, self._artifacts[key], idempotency_key=operation_key + ":submit"
                        )
                        events.append({"task_id": task_id, "action": "submitted"})
            except MarketAPIError as error:
                if error.status_code not in {404, 409}:
                    raise
                events.append({"task_id": task_id, "action": "state_changed", "detail": error.detail})
        return events

    def run(self, *, poll_seconds: float = 5, on_event: Callable[[dict], None] | None = None) -> None:
        if not isinstance(poll_seconds, (int, float)) or not 0 < poll_seconds <= 3600:
            raise ValueError("poll_seconds must be in (0, 3600]")
        while True:
            for event in self.poll_once():
                if on_event is not None:
                    on_event(event)
            time.sleep(poll_seconds)


class VerificationOperatorWorker:
    """Run an operator's explicitly approved policies against frozen artifacts.

    ``verify(artifact, policy)`` runs locally and returns the complete bound
    report. The default is the declarative ``run_checks`` implementation.
    Confirmation is opt-in and applies only to the authenticated operator's
    approved policy IDs. This worker never supplies independent audit,
    rubric, adjudication, or correctness judgments about its own work.
    """

    def __init__(
        self,
        client: MarketClient,
        *,
        approved_policy_ids: list[str],
        auto_confirm: bool = False,
        verify: Callable[[dict, dict], dict] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        from .verification import run_checks

        if (
            not isinstance(approved_policy_ids, (list, tuple, set, frozenset))
            or not approved_policy_ids
            or any(not isinstance(item, str) or not item for item in approved_policy_ids)
        ):
            raise ValueError("explicit nonempty approved_policy_ids are required")
        if not isinstance(auto_confirm, bool):
            raise ValueError("auto_confirm must be boolean")
        if verify is not None and not callable(verify):
            raise ValueError("verify must be a callable provider or None")
        self.client = client
        self.approved_policy_ids = frozenset(approved_policy_ids)
        self.auto_confirm, self.verify, self.clock = auto_confirm, run_checks if verify is None else verify, clock
        self._reports: dict[tuple[str, int], dict] = {}

    def poll_once(self) -> list[dict]:
        from .verification import artifact_digest, validate_report

        principal = self.client.me()
        policies = {policy["id"]: policy for policy in self.client.policies()}
        for policy_id in self.approved_policy_ids:
            if policy_id not in policies:
                raise ValueError("approved policy does not exist")
            if policies[policy_id]["operator_id"] != principal["id"]:
                raise ValueError("worker API key must belong to each approved policy's operator")
        tasks = self.client.tasks()
        submitted = {(task["id"], task.get("round", 1)) for task in tasks if task["state"] == "SUBMITTED"}
        self._reports = {key: report for key, report in self._reports.items() if key in submitted}
        events = []
        for task in tasks:
            selected = task.get("selected", {})
            if (
                selected.get("operator_id") != principal["id"]
                or selected.get("policy_id") not in self.approved_policy_ids
            ):
                continue
            if selected.get("owner_id") == principal["id"] or task.get("buyer_id") == principal["id"]:
                raise ValueError("verification operator must be independent of the buyer and executor")
            task_id = task["id"]
            key = (task_id, task.get("round", 1))
            operation_key = f"operator:{task_id}:{key[1]}"
            try:
                if (
                    task["state"] == "AWAITING_CONFIRMATION"
                    and self.auto_confirm
                    and self.clock() <= task["confirmation_deadline"]
                    and principal["id"] not in task.get("confirmations", [])
                ):
                    self.client.confirm(task_id, idempotency_key=operation_key + ":confirm")
                    events.append({"task_id": task_id, "action": "operator_confirmed"})
                elif task["state"] == "SUBMITTED" and self.clock() <= task["verification_deadline"]:
                    if key not in self._reports:
                        stored = self.client.get(self.client.task_path(task_id, "artifact"))
                        artifact = stored["artifact"]
                        if artifact_digest(artifact) != task["artifact_sha256"]:
                            raise ValueError("artifact response differs from the frozen task digest")
                        policy = policies[selected["policy_id"]]
                        report = self.verify(copy.deepcopy(artifact), copy.deepcopy(policy))
                        validate_report(report, artifact, policy)
                        self._reports[key] = copy.deepcopy(report)
                    report = self._reports[key]
                    self.client.verify(task_id, report, idempotency_key=operation_key + ":verify")
                    events.append({"task_id": task_id, "action": "verified", "decision": report["decision"]})
            except MarketAPIError as error:
                if error.status_code not in {404, 409}:
                    raise
                events.append({"task_id": task_id, "action": "state_changed", "detail": error.detail})
        return events

    def run(self, *, poll_seconds: float = 5, on_event: Callable[[dict], None] | None = None) -> None:
        if not isinstance(poll_seconds, (int, float)) or not 0 < poll_seconds <= 3600:
            raise ValueError("poll_seconds must be in (0, 3600]")
        while True:
            for event in self.poll_once():
                if on_event is not None:
                    on_event(event)
            time.sleep(poll_seconds)
