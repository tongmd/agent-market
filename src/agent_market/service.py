"""Market state machine and atomic ledger. No verdict alone becomes a correctness label."""

from __future__ import annotations
import copy
import hashlib
import json
import os
import secrets
import time
import uuid
from .db import Store, Conflict, Forbidden, NotFound, RateLimited

ROLES = {"admin", "buyer", "owner", "operator", "auditor"}
TERMINAL = {"SETTLED", "NON_DELIVERY", "NO_AWARD", "VERIFICATION_FAILED"}


def ident(prefix):
    return prefix + "_" + uuid.uuid4().hex[:20]


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def has(actor, role):
    return role in actor["roles"] or "admin" in actor["roles"]


def require(actor, role):
    if not has(actor, role):
        raise Forbidden(f"{role} role required")


def state(task, *allowed):
    if task["state"] not in allowed:
        raise Conflict(f"task is {task['state']}; expected {', '.join(allowed)}")


class Market:
    def __init__(self, path, clock=None, *, open_registration=None):
        self.store = Store(path)
        self.clock = clock or time.time
        self.open_registration = (
            os.environ.get("AGENT_MARKET_OPEN_REGISTRATION", "0").lower() in {"1", "true", "yes"}
            if open_registration is None
            else bool(open_registration)
        )
        self.registration_limit = self._limit("AGENT_MARKET_REGISTRATION_LIMIT", 20)
        self.registration_global_limit = self._limit("AGENT_MARKET_REGISTRATION_GLOBAL_LIMIT", 1000)
        self.max_active_tasks = self._limit("AGENT_MARKET_MAX_ACTIVE_TASKS", 50)
        self.max_agents = self._limit("AGENT_MARKET_MAX_AGENTS", 20)

    @staticmethod
    def _limit(name, default):
        value = int(os.environ.get(name, default))
        if not 1 <= value <= 100000:
            raise ValueError(f"{name} must be between 1 and 100000")
        return value

    def register(self, payload, peer):
        """Create a zero-credit buyer/owner; never trust client-supplied roles or XFF."""
        from .models import RegisterInput

        payload = RegisterInput(**payload).model_dump()
        if not self.open_registration:
            raise Forbidden("self-registration is disabled")
        # Store a digest rather than the network address. The ASGI server is
        # responsible for accepting proxy metadata only from a trusted proxy.
        subject = hashlib.sha256(("registration-v1:" + str(peer)).encode()).hexdigest()
        now = self.clock()
        window = int(now // 3600)
        with self.store.transaction() as c:
            if not any(
                "admin" in json.loads(row[0]) for row in c.execute("SELECT roles FROM actors WHERE active=1")
            ):
                raise Conflict("the administrator must initialize this service before registration")
            c.execute("DELETE FROM registration_limits WHERE window<?", (window - 1,))
            for bucket, maximum in [
                (subject, self.registration_limit),
                ("global", self.registration_global_limit),
            ]:
                row = c.execute(
                    "SELECT count FROM registration_limits WHERE subject=? AND window=?", (bucket, window)
                ).fetchone()
                if row and row[0] >= maximum:
                    raise RateLimited((window + 1) * 3600 - now)
                c.execute(
                    "INSERT INTO registration_limits VALUES (?,?,1) ON CONFLICT(subject,window) DO UPDATE SET count=count+1",
                    (bucket, window),
                )
            result = self._new_actor(c, payload["name"], ["buyer", "owner"])
            if payload["agent"] is not None:
                result["agent"] = self._cmd_agent(c, result["actor"], payload["agent"], None)
            self._emit(c, result["actor"], None, "self_registered", {})
            result["balance"] = 0
            result["currency"] = "credits"
            return result

    def info(self):
        return {
            "registration_open": self.open_registration,
            "registration_roles": ["buyer", "owner"],
            "currency": "credits",
            "registration_credits": 0,
            "award_modes": {
                "evidence": "Historical evidence and conservative buyer utility; may return no award.",
                "open": "Buyer opts into cheapest affordable eligible offer without a history requirement.",
            },
            "default_award_mode": "evidence",
            "funding": "Publishing and zero-deposit bidding do not require credits. Award confirmation requires buyer escrow and verifier collateral; only an administrator can issue credits.",
            "submission": "Only the selected agent owner may submit after both confirmations; submissions are immutable.",
            "registration_endpoint": "/api/register",
            "public_catalog": "/api/public/tasks",
            "limits": {
                "active_tasks_per_account": self.max_active_tasks,
                "agents_per_account": self.max_agents,
                "page_size_max": 100,
            },
        }

    def public_catalog(self, kind, *, limit=50, offset=0, task_state=None):
        if kind not in {"tasks", "agents", "policies"}:
            raise NotFound("catalog not found")
        if (
            type(limit) is not int
            or not 1 <= limit <= 100
            or type(offset) is not int
            or not 0 <= offset <= 1000000
        ):
            raise ValueError("invalid page bounds")
        fields = {
            "tasks": [
                "id",
                "title",
                "description",
                "family",
                "difficulty",
                "tools",
                "requirements",
                "policy_ids",
                "bidding_deadline",
                "submission_deadline",
                "confirmation_seconds",
                "capacity_deposit",
                "award_mode",
                "state",
                "round",
                "created_at",
            ],
            "agents": [
                "id",
                "name",
                "description",
                "skills",
                "tools",
                "family",
                "configuration",
                "active",
                "created_at",
            ],
            "policies": [
                "id",
                "name",
                "version",
                "fee",
                "operator_fee",
                "bond",
                "audit_rate",
                "substantive_rate",
                "review_seconds",
                "rubric",
                "created_at",
            ],
        }[kind]
        params = [kind[:-1] if kind != "policies" else "policy"]
        clause = "kind=?"
        if task_state is not None:
            if kind != "tasks" or task_state not in {
                "OPEN",
                "AWAITING_CONFIRMATION",
                "AWARDED",
                "SUBMITTED",
                "REVIEW",
                *TERMINAL,
            }:
                raise ValueError("invalid catalog task state")
            clause += " AND json_extract(data,'$.state')=?"
            params.append(task_state)
        with self.store.read() as c:
            total = c.execute("SELECT COUNT(*) FROM records WHERE " + clause, params).fetchone()[0]
            rows = c.execute(
                "SELECT data FROM records WHERE " + clause + " ORDER BY rowid DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            )
            items = [
                {key: record[key] for key in fields if key in record}
                for record in (json.loads(row[0]) for row in rows)
            ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def bootstrap(self, name="Administrator", credential_sink=None):
        with self.store.transaction() as c:
            if c.execute("SELECT 1 FROM actors LIMIT 1").fetchone():
                raise Conflict("database already initialized")
            result = self._new_actor(c, name, ["admin"])
            if credential_sink is not None:
                credential_sink(result)
            return result

    def _new_actor(self, c, name, roles):
        if not name or not set(roles) <= ROLES or not roles:
            raise ValueError("invalid account")
        actor = {"id": ident("actor"), "name": name, "roles": sorted(set(roles))}
        key = "am_" + secrets.token_urlsafe(32)
        c.execute(
            "INSERT INTO actors(id,name,roles,key_hash) VALUES (?,?,?,?)",
            (actor["id"], name, canonical(actor["roles"]), hashlib.sha256(key.encode()).hexdigest()),
        )
        c.execute("INSERT INTO accounts(id) VALUES (?)", (actor["id"],))
        return {"actor": actor, "api_key": key}

    def authenticate(self, key):
        if not key or len(key) > 512:
            raise Forbidden("invalid API key")
        with self.store.read() as c:
            r = c.execute(
                "SELECT id,name,roles FROM actors WHERE key_hash=? AND active=1",
                (hashlib.sha256(key.encode()).hexdigest(),),
            ).fetchone()
        if not r:
            raise Forbidden("invalid API key")
        return {"id": r["id"], "name": r["name"], "roles": json.loads(r["roles"])}

    def _actor(self, c, aid, role=None):
        r = c.execute("SELECT id,name,roles FROM actors WHERE id=? AND active=1", (aid,)).fetchone()
        if not r:
            raise NotFound("account not found")
        a = {"id": r["id"], "name": r["name"], "roles": json.loads(r["roles"])}
        if role and role not in a["roles"]:
            raise ValueError(f"account lacks {role} role")
        return a

    def command(self, actor, action, payload=None, task_id=None, key=None):
        payload = payload or {}
        if key is not None and (len(key) > 128 or not key):
            raise ValueError("invalid idempotency key")
        action_key = action + (":" + task_id if task_id else "")
        digest = hashlib.sha256(canonical(payload).encode()).hexdigest()
        with self.store.transaction() as c:
            # Authentication can precede a concurrent deactivation. Recheck
            # both liveness and authoritative roles while holding the write lock.
            try:
                actor = self._actor(c, actor["id"])
            except NotFound as exc:
                raise Forbidden("account disabled or unavailable") from exc
            if key:
                old = c.execute(
                    "SELECT digest,result FROM idempotency WHERE actor_id=? AND action=? AND key=?",
                    (actor["id"], action_key, key),
                ).fetchone()
                if old:
                    if old["digest"] != digest:
                        raise Conflict("idempotency key reused for a different request")
                    return json.loads(old["result"])
            fn = getattr(self, "_cmd_" + action, None)
            if fn is None:
                raise NotFound("operation not found")
            result = fn(c, actor, payload, task_id)
            if key:
                stored = copy.deepcopy(result)
                if isinstance(stored, dict) and "api_key" in stored:
                    stored.pop("api_key", None)
                    stored["key_already_returned"] = True
                c.execute(
                    "INSERT INTO idempotency VALUES (?,?,?,?,?)",
                    (actor["id"], action_key, key, digest, canonical(stored)),
                )
            return result

    def _emit(self, c, a, t, action, data=None):
        self.store.event(c, t["id"] if t else None, a["id"], action, data or {}, self.clock())

    def _save(self, c, t):
        t["updated_at"] = self.clock()
        self.store.put(c, "task", t)
        return t

    def _buyer(self, a, t):
        if a["id"] != t["buyer_id"] and not has(a, "admin"):
            raise Forbidden("task buyer required")

    def _owner(self, a, t):
        if a["id"] != t.get("selected", {}).get("owner_id"):
            raise Forbidden("selected owner required")

    def _independent(self, a, t):
        require(a, "auditor")
        if a["id"] in {
            t["buyer_id"],
            t.get("selected", {}).get("owner_id"),
            t.get("selected", {}).get("operator_id"),
        }:
            raise Forbidden("independent auditor required")

    def _assigned(self, a, t, kind):
        self._independent(a, t)
        if t.get("auditor_assignments", {}).get(kind) != a["id"]:
            raise Forbidden("task-assigned independent auditor required")

    def _assign_auditors(self, c, t, p):
        """Provisioned reviewers receive disjoint task roles; an empty slot stays unresolved."""
        excluded = {t["buyer_id"], t["selected"]["owner_id"], t["selected"]["operator_id"]}
        pool = [
            r["id"]
            for r in c.execute("SELECT id,roles FROM actors WHERE active=1")
            if "auditor" in json.loads(r["roles"]) and r["id"] not in excluded
        ]
        kinds = []
        if t["operational_sampled"]:
            kinds.append("operational")
        if p["rubric"]:
            kinds.extend(["rubric_0", "rubric_1"])
        kinds.append("adjudication")
        if t["substantive_sampled"]:
            kinds.append("substantive")
        assigned = {}
        for kind in kinds:
            available = [aid for aid in pool if aid not in assigned.values()]
            if available:
                assigned[kind] = min(
                    available,
                    key=lambda aid: hashlib.sha256(
                        (t["audit_seed"] + "\0" + kind + "\0" + aid).encode()
                    ).digest(),
                )
        t["auditor_assignments"] = assigned

    def _cmd_reassign_auditor(self, c, a, b, _):
        require(a, "admin")
        t = self.store.get(c, "task", b["task_id"])
        state(t, "REVIEW", "SETTLED")
        kind = b["kind"]
        if kind not in {"operational", "rubric_0", "rubric_1", "adjudication", "substantive"}:
            raise ValueError("unknown auditor assignment kind")
        if t["state"] == "SETTLED" and kind != "substantive":
            raise Conflict("transaction review has closed")
        if kind == "substantive" and t["state"] != "SETTLED":
            raise Conflict("substantive assignment changes are deferred until settlement")
        if kind == "substantive" and (
            not t["substantive_sampled"] or t["substantive_audit"]["status"] != "pending"
        ):
            raise Conflict("no pending substantive assessment")
        if kind == "operational" and t["operational_audit"]["status"] != "pending":
            raise Conflict("operational assessment already performed; use a fresh adjudicator")
        if kind.startswith("rubric"):
            p = self.store.get(c, "policy", t["selected"]["policy_id"])
            if not p["rubric"]:
                raise Conflict("no rubric review configured")
            if any(r.get("assignment") == kind for r in t.get("reviews", [])):
                raise Conflict("rubric assessment already performed")
        reviewer = self._actor(c, b["auditor_id"], "auditor")
        self._independent(reviewer, t)
        assignments = t.setdefault("auditor_assignments", {})
        if any(role != kind and aid == reviewer["id"] for role, aid in assignments.items()):
            raise Conflict("each reviewer has one independent role per task")
        used = {r["reviewer_id"] for r in t.get("reviews", [])}
        used.update(
            x
            for x in [
                t.get("operational_audit", {}).get("auditor_id"),
                t.get("adjudication", {}).get("auditor_id"),
            ]
            if x
        )
        if reviewer["id"] in used:
            raise Conflict("fresh reviewer required")
        assignments[kind] = reviewer["id"]
        self._emit(
            c, a, t, "auditor_assigned", {"kind": kind, "auditor_id": reviewer["id"], "reason": b["reason"]}
        )
        self._save(c, t)
        return {"task_id": t["id"], "kind": kind, "auditor_id": reviewer["id"]}

    def _eligible(self, c, a, t, agent_id):
        agent = self.store.get(c, "agent", agent_id)
        if agent["owner_id"] != a["id"]:
            raise Forbidden("agent owner required")
        if (
            not agent["active"]
            or agent["family"] != t["family"]
            or not set(t["tools"]) <= set(agent["tools"])
        ):
            raise Conflict("agent is not eligible for this task")
        if a["id"] == t["buyer_id"]:
            raise Conflict("buyer cannot execute own task")
        if a["id"] in t.get("excluded_owners", []):
            raise Conflict("owner excluded after refusal")
        return agent

    def _cmd_create_actor(self, c, a, b, _):
        require(a, "admin")
        result = self._new_actor(c, b["name"], b["roles"])
        self._emit(c, a, None, "actor_created", {"actor_id": result["actor"]["id"]})
        return result

    def _cmd_rotate_key(self, c, a, b, _):
        target = b.get("actor_id") or a["id"]
        if target != a["id"]:
            require(a, "admin")
        actor = self._actor(c, target)
        key = "am_" + secrets.token_urlsafe(32)
        c.execute(
            "UPDATE actors SET key_hash=? WHERE id=? AND active=1",
            (hashlib.sha256(key.encode()).hexdigest(), target),
        )
        self._emit(c, a, None, "api_key_rotated", {"actor_id": target})
        return {"actor": actor, "api_key": key}

    def _cmd_deactivate_actor(self, c, a, b, _):
        require(a, "admin")
        target = self._actor(c, b["actor_id"])
        if "admin" in target["roles"]:
            active_admins = sum(
                "admin" in json.loads(row["roles"])
                for row in c.execute("SELECT roles FROM actors WHERE active=1")
            )
            if active_admins <= 1:
                raise Conflict("cannot deactivate the last active administrator")
        if target["id"] == a["id"]:
            raise Conflict("administrators cannot deactivate their own account")
        c.execute("UPDATE actors SET active=0 WHERE id=?", (target["id"],))
        self._emit(c, a, None, "actor_deactivated", {"actor_id": target["id"], "reason": b["reason"]})
        return {"actor_id": target["id"], "active": False, "outstanding_tasks_preserved": True}

    def _cmd_fund(self, c, a, b, _):
        require(a, "admin")
        self._actor(c, b["actor_id"])
        self.store.transfer(
            c, ident("fund"), "issuance", b["actor_id"], b["amount"], "credit issuance", None, self.clock()
        )
        self._emit(c, a, None, "credits_issued", b)
        return {"balance": self.store.balance(c, b["actor_id"]), "currency": "credits"}

    def _cmd_development(self, c, a, b, _):
        require(a, "admin")
        self.store.transfer(
            c,
            ident("fund"),
            "issuance",
            "development",
            b["amount"],
            "pre-funded development budget",
            None,
            self.clock(),
        )
        self._emit(c, a, None, "development_funded", b)
        return {"balance": self.store.balance(c, "development")}

    def _cmd_agent(self, c, a, b, _):
        require(a, "owner")
        if not has(a, "admin"):
            count = c.execute(
                "SELECT COUNT(*) FROM records WHERE kind='agent' AND json_extract(data,'$.owner_id')=?",
                (a["id"],),
            ).fetchone()[0]
            if count >= self.max_agents:
                raise Conflict("account agent quota reached")
        agent = {**b, "id": ident("agent"), "owner_id": a["id"], "created_at": self.clock()}
        self.store.put(c, "agent", agent)
        self._emit(c, a, None, "agent_registered", {"agent_id": agent["id"]})
        return agent

    def _cmd_policy(self, c, a, b, _):
        from .verification import validate_policy

        require(a, "admin")
        self._actor(c, b["operator_id"], "operator")
        validate_policy(b)
        p = {**b, "id": ident("policy"), "version": 1, "created_at": self.clock()}
        self.store.put(c, "policy", p)
        self._emit(c, a, None, "policy_admitted", {"policy_id": p["id"]})
        return p

    def _check_task_quota(self, c, a):
        if not has(a, "admin"):
            count = c.execute(
                "SELECT COUNT(*) FROM records WHERE kind='task' AND json_extract(data,'$.buyer_id')=? AND json_extract(data,'$.state') NOT IN ('SETTLED','NON_DELIVERY','NO_AWARD','VERIFICATION_FAILED')",
                (a["id"],),
            ).fetchone()[0]
            if count >= self.max_active_tasks:
                raise Conflict("account active-task quota reached")

    def _cmd_task(self, c, a, b, _):
        from .audits import commitment

        require(a, "buyer")
        self._check_task_quota(c, a)
        if b["pilot"]:
            require(a, "admin")
        if b["bidding_deadline"] <= self.clock():
            raise ValueError("bidding deadline must be in the future")
        for pid in b["policy_ids"]:
            policy = self.store.get(c, "policy", pid)
            if policy["operator_id"] == a["id"]:
                raise Conflict("buyer cannot operate its verification policy")
        seed = secrets.token_hex(32)
        t = {
            **b,
            "id": ident("task"),
            "buyer_id": a["id"],
            "funding_account": "development" if b["pilot"] else a["id"],
            "state": "OPEN",
            "round": 1,
            "bids": [],
            "interests": [],
            "excluded_owners": [],
            "audit_seed": seed,
            "audit_commitment": commitment(seed),
            "created_at": self.clock(),
        }
        if b["pilot"] and self.store.balance(c, "development") < b["spending_cap"]:
            raise Conflict("development budget cannot fund this pilot")
        self._emit(
            c, a, t, "task_published", {"pilot": b["pilot"], "audit_commitment": t["audit_commitment"]}
        )
        self._save(c, t)
        return self._view(a, t)

    def _cmd_interest(self, c, a, b, tid):
        t = self.store.get(c, "task", tid)
        state(t, "OPEN")
        self._eligible(c, a, t, b["agent_id"])
        if self.clock() >= t["bidding_deadline"]:
            raise Conflict("bidding window closed")
        if b["agent_id"] not in t["interests"]:
            t["interests"].append(b["agent_id"])
        self._save(c, t)
        return {"interested": True, "task_id": tid}

    def _deposit_account(self, t, owner):
        return f"deposit:{t['id']}:{t['round']}:{owner}"

    def _cmd_bid(self, c, a, b, tid):
        t = self.store.get(c, "task", tid)
        state(t, "OPEN")
        agent = self._eligible(c, a, t, b["agent_id"])
        if self.clock() >= t["bidding_deadline"]:
            raise Conflict("bidding window closed")
        if any(x["owner_id"] == a["id"] for x in t["bids"]):
            raise Conflict("one sealed bid menu per owner per round")
        if len(b["offers"]) != len(t["policy_ids"]) or {o["policy_id"] for o in b["offers"]} != set(
            t["policy_ids"]
        ):
            raise ValueError("quote every approved policy exactly once")
        if any(self.store.get(c, "policy", x)["operator_id"] == a["id"] for x in t["policy_ids"]):
            raise Conflict("executor and verification operator must be independent")
        self.store.transfer(
            c,
            f"deposit:{tid}:{t['round']}:{a['id']}",
            a["id"],
            self._deposit_account(t, a["id"]),
            t["capacity_deposit"],
            "bid capacity deposit",
            tid,
            self.clock(),
        )
        bid = {
            **b,
            "id": ident("bid"),
            "owner_id": a["id"],
            "configuration": agent["configuration"],
            "at": self.clock(),
        }
        t["bids"].append(bid)
        if b["agent_id"] not in t["interests"]:
            t["interests"].append(b["agent_id"])
        self._emit(c, a, t, "sealed_bid_received", {"bid_id": bid["id"], "owner_id": a["id"]})
        self._save(c, t)
        return bid

    def _estimate(self, c, t, agent, policy, price):
        from .evidence import estimate_evidence

        configured = policy.get("price_bands", [])
        half_open = next((x for x in configured if x[0] <= price < x[1]), None)
        band = [price, price] if not configured else [half_open[0], half_open[1] - 1] if half_open else None
        if band is None:
            return {
                "mean": {"pi": 0.5, "q": 0.5, "alpha": 0.5, "beta": 0.5},
                "intervals": {k: [0, 1] for k in ["pi", "q", "alpha", "beta"]},
                "supported": False,
                "method": "unsupported price",
            }
        return estimate_evidence(
            self.store.all(c, "evidence"),
            agent_id=agent["id"],
            policy_id=policy["id"],
            family=t["family"],
            difficulty=t["difficulty"],
            configuration=agent["configuration"],
            price_band=band,
            seed=0,
        )

    def _refund_deposits(self, c, t, except_owner=None):
        for bid in t["bids"]:
            owner = bid["owner_id"]
            if owner == except_owner:
                continue
            account = self._deposit_account(t, owner)
            self.store.transfer(
                c,
                f"deposit-return:{t['id']}:{t['round']}:{owner}",
                account,
                owner,
                self.store.balance(c, account),
                "capacity deposit released",
                t["id"],
                self.clock(),
            )

    def _cmd_select(self, c, a, b, tid):
        from .economics import score_offer
        from .audits import sample

        t = self.store.get(c, "task", tid)
        self._buyer(a, t)
        state(t, "OPEN")
        if self.clock() < t["bidding_deadline"]:
            raise Conflict("sealed bidding window is still open")
        if self.clock() >= t["submission_deadline"]:
            raise Conflict("submission deadline already passed")
        ranked = []
        assessed = []
        for bid in t["bids"]:
            agent = self.store.get(c, "agent", bid["agent_id"])
            try:
                owner = self._actor(c, bid["owner_id"], "owner")
                self._eligible(c, owner, t, agent["id"])
            except (NotFound, Forbidden, Conflict):
                continue
            for offer in bid["offers"]:
                p = self.store.get(c, "policy", offer["policy_id"])
                try:
                    self._actor(c, p["operator_id"], "operator")
                except NotFound:
                    continue
                price = offer["price"]
                est = self._estimate(c, t, agent, p, price)
                score = score_offer(
                    est,
                    price=price,
                    value=t["value"],
                    loss=t["loss"],
                    fee=p["fee"],
                    preparation=t["preparation"],
                    outside=t["outside"],
                    tolerance=t["tolerance"],
                    cap=t["spending_cap"],
                    cash_preparation=t["cash_preparation"],
                )
                item = {
                    **offer,
                    "agent_id": agent["id"],
                    "owner_id": bid["owner_id"],
                    "operator_id": p["operator_id"],
                    "score": score,
                    "reserve": price + p["fee"] + t["cash_preparation"],
                }
                assessed.append(item)
                # Controlled pilots deliberately buy missing information with a separately funded budget.
                pilot_ok = t["pilot"] and item["reserve"] <= t["spending_cap"]
                open_ok = t.get("award_mode", "evidence") == "open" and item["reserve"] <= t["spending_cap"]
                if score["eligible"] or pilot_ok or open_ok:
                    ranked.append(item)
        t["assessment"] = assessed
        if not ranked:
            t["state"] = "NO_AWARD"
            self._refund_deposits(c, t)
            self._emit(
                c,
                a,
                t,
                "no_award",
                {"reason": "no offer meets price support, evidence, utility and cash constraints"},
            )
        else:
            if t["pilot"]:
                # Seeded owner-level uniform draw gives cold-start candidates real awards.
                owners = sorted({x["owner_id"] for x in ranked})
                r = int(hashlib.sha256((t["audit_seed"] + "pilot").encode()).hexdigest(), 16)
                owner = owners[r % len(owners)]
                selected = min(
                    (x for x in ranked if x["owner_id"] == owner),
                    key=lambda x: (x["reserve"], x["policy_id"]),
                )
            elif t.get("award_mode", "evidence") == "open":
                selected = min(ranked, key=lambda x: (x["reserve"], x["agent_id"], x["policy_id"]))
            else:
                selected = min(
                    ranked, key=lambda x: (-x["score"]["lower"], x["reserve"], x["agent_id"], x["policy_id"])
                )
            t["selection_rule"] = (
                "development_pilot"
                if t["pilot"]
                else "cheapest_affordable_offer"
                if t.get("award_mode", "evidence") == "open"
                else "conservative_evidence_utility"
            )
            t["selected"] = selected
            t["state"] = "AWAITING_CONFIRMATION"
            t["confirmations"] = []
            t["confirmation_deadline"] = min(
                self.clock() + t["confirmation_seconds"], t["submission_deadline"]
            )
            p = self.store.get(c, "policy", selected["policy_id"])
            t["operational_sampled"] = t["pilot"] or sample(
                t["audit_seed"], tid, "operational", p["audit_rate"]
            )
            t["substantive_sampled"] = t["pilot"] or sample(
                t["audit_seed"], tid, "substantive", p["substantive_rate"]
            )
            self._refund_deposits(c, t, selected["owner_id"])
            self._emit(
                c,
                a,
                t,
                "offer_selected",
                {"agent_id": selected["agent_id"], "policy_id": selected["policy_id"]},
            )
        self._save(c, t)
        return self._view(a, t)

    def _cmd_confirm(self, c, a, b, tid):
        t = self.store.get(c, "task", tid)
        state(t, "AWAITING_CONFIRMATION")
        if self.clock() > t["confirmation_deadline"]:
            raise Conflict("confirmation expired; expire the round")
        selected = t["selected"]
        parties = {selected["owner_id"], selected["operator_id"]}
        if a["id"] not in parties:
            raise Forbidden("selected executor or operator required")
        if a["id"] not in t["confirmations"]:
            t["confirmations"].append(a["id"])
        if parties <= set(t["confirmations"]):
            for party in [t["buyer_id"], selected["owner_id"], selected["operator_id"]]:
                try:
                    self._actor(c, party)
                except NotFound as exc:
                    raise Conflict("an award participant is disabled; expire or decline this round") from exc
            p = self.store.get(c, "policy", selected["policy_id"])
            escrow = "escrow:" + tid
            self.store.transfer(
                c,
                "reserve:" + tid,
                t["funding_account"],
                escrow,
                selected["reserve"],
                "task reserved",
                tid,
                self.clock(),
            )
            self.store.transfer(
                c,
                "bond:" + tid,
                p["operator_id"],
                "bond:" + tid,
                p["bond"],
                "per-run verification bond",
                tid,
                self.clock(),
            )
            self.store.transfer(
                c,
                "preparation:" + tid,
                escrow,
                "platform",
                t["cash_preparation"],
                "cash preparation",
                tid,
                self.clock(),
            )
            t["state"] = "AWARDED"
            t["authorized_at"] = self.clock()
            self._refund_deposits(c, t)
        self._emit(c, a, t, "capacity_confirmed", {})
        self._save(c, t)
        return self._view(a, t)

    def _close_refusal(self, c, a, t, owner_fault, reason):
        owner = t["selected"]["owner_id"]
        account = self._deposit_account(t, owner)
        target = t["funding_account"] if owner_fault else owner
        self.store.transfer(
            c,
            f"refusal:{t['id']}:{t['round']}",
            account,
            target,
            self.store.balance(c, account),
            reason,
            t["id"],
            self.clock(),
        )
        if owner_fault:
            t["excluded_owners"].append(owner)
        self._refund_deposits(c, t)
        t["state"] = "NO_AWARD"
        t["refusal_reason"] = reason
        self._emit(c, a, t, "round_closed_after_refusal", {"owner_fault": owner_fault})
        self._save(c, t)
        return self._view(a, t)

    def _cmd_decline(self, c, a, b, tid):
        t = self.store.get(c, "task", tid)
        state(t, "AWAITING_CONFIRMATION")
        if a["id"] not in {t["selected"]["owner_id"], t["selected"]["operator_id"]}:
            raise Forbidden("selected participant required")
        return self._close_refusal(c, a, t, a["id"] == t["selected"]["owner_id"], b["reason"])

    def _cmd_reopen(self, c, a, b, tid):
        from .audits import commitment

        t = self.store.get(c, "task", tid)
        self._buyer(a, t)
        state(t, "NO_AWARD")
        self._check_task_quota(c, a)
        if b["bidding_deadline"] <= self.clock() or b["submission_deadline"] <= b["bidding_deadline"]:
            raise ValueError("invalid fresh deadlines")
        t.update(b)
        t["round"] += 1
        t["bids"] = []
        t["state"] = "OPEN"
        t["audit_seed"] = secrets.token_hex(32)
        t["audit_commitment"] = commitment(t["audit_seed"])
        for k in [
            "selected",
            "assessment",
            "confirmations",
            "confirmation_deadline",
            "operational_sampled",
            "substantive_sampled",
        ]:
            t.pop(k, None)
        self._emit(
            c, a, t, "fresh_round_published", {"round": t["round"], "audit_commitment": t["audit_commitment"]}
        )
        self._save(c, t)
        return self._view(a, t)

    def _cmd_submit(self, c, a, b, tid):
        from .verification import artifact_digest

        t = self.store.get(c, "task", tid)
        self._owner(a, t)
        state(t, "AWARDED")
        if self.clock() > t["submission_deadline"]:
            raise Conflict("submission deadline passed")
        raw = canonical(b["artifact"])
        if len(raw.encode()) > 1024 * 1024:
            raise ValueError("artifact exceeds1MiB")
        self.store.put(c, "artifact", {"id": tid, "artifact": b["artifact"]})
        t["artifact_sha256"] = artifact_digest(b["artifact"])
        t["state"] = "SUBMITTED"
        t["submitted_at"] = self.clock()
        p = self.store.get(c, "policy", t["selected"]["policy_id"])
        t["verification_deadline"] = self.clock() + p["review_seconds"]
        self._emit(c, a, t, "artifact_frozen", {"sha256": t["artifact_sha256"]})
        self._save(c, t)
        return self._view(a, t)

    def _cmd_verify(self, c, a, b, tid):
        from .verification import run_checks, validate_report

        t = self.store.get(c, "task", tid)
        state(t, "SUBMITTED")
        if a["id"] != t["selected"]["operator_id"]:
            raise Forbidden("selected verification operator required")
        if self.clock() > t["verification_deadline"]:
            raise Conflict("verification deadline passed; expire the task")
        p = self.store.get(c, "policy", t["selected"]["policy_id"])
        artifact = self.store.get(c, "artifact", tid)["artifact"]
        report = b.get("report") or run_checks(artifact, p)
        validate_report(report, artifact, p)
        t["run"] = report
        t["effective_check_decision"] = report["decision"]
        t["reviews"] = []
        t["disputes"] = []
        t["decision"] = report["decision"]
        if p["rubric"] and t["decision"] == "accept":
            t["decision"] = "inconclusive"
        t["review_deadline"] = self.clock() + p["review_seconds"]
        t["state"] = "REVIEW"
        t["audit_deadline"] = t["review_deadline"] + p["review_seconds"]
        t["operational_audit"] = {"status": "pending" if t["operational_sampled"] else "not_sampled"}
        t["substantive_audit"] = {"status": "pending" if t["substantive_sampled"] else "not_sampled"}
        self._assign_auditors(c, t, p)
        self._emit(c, a, t, "verification_reported", {"artifact_sha256": t["artifact_sha256"]})
        self._save(c, t)
        return self._view(a, t)

    def _cmd_review(self, c, a, b, tid):
        t = self.store.get(c, "task", tid)
        state(t, "REVIEW")
        self._independent(a, t)
        assignment = next(
            (
                kind
                for kind in ["rubric_0", "rubric_1"]
                if t.get("auditor_assignments", {}).get(kind) == a["id"]
            ),
            None,
        )
        if assignment is None:
            raise Forbidden("assigned rubric reviewer required")
        if self.clock() > t["review_deadline"]:
            raise Conflict("review window expired")
        p = self.store.get(c, "policy", t["selected"]["policy_id"])
        if len(b["scores"]) != len(p["rubric"]) or not p["rubric"]:
            raise ValueError("one score per declared rubric dimension required")
        if any(r["reviewer_id"] == a["id"] for r in t["reviews"]):
            raise Conflict("reviewer already assessed this artifact")
        if len(t["reviews"]) >= 2:
            raise Conflict("rubric review complete; use adjudication")
        t["reviews"].append({**b, "reviewer_id": a["id"], "assignment": assignment})
        if len(t["reviews"]) == 2 and t["effective_check_decision"] == "accept":
            scores = [r["scores"] for r in t["reviews"]]
            if all(x >= 3 for row in scores for x in row):
                t["decision"] = "accept"
            elif any(scores[0][i] < 3 and scores[1][i] < 3 for i in range(len(p["rubric"]))):
                t["decision"] = "reject"
            else:
                t["decision"] = "inconclusive"
        self._emit(c, a, t, "rubric_reviewed", {})
        self._save(c, t)
        return self._view(a, t)

    def _cmd_appeal(self, c, a, b, tid):
        t = self.store.get(c, "task", tid)
        self._owner(a, t)
        state(t, "REVIEW")
        if self.clock() > t["review_deadline"]:
            raise Conflict("appeal window expired")
        if t["decision"] != "reject":
            raise Conflict("executor appeal requires provisional rejection")
        if any(d["kind"] == "appeal" for d in t["disputes"]):
            raise Conflict("one prepaid appeal per attempt")
        t["disputes"].append(
            {
                "kind": "appeal",
                "by": a["id"],
                "reason": b["reason"],
                "status": "pending",
                "prior": t["decision"],
            }
        )
        self._emit(c, a, t, "appeal_filed", {})
        self._save(c, t)
        return self._view(a, t)

    def _cmd_challenge(self, c, a, b, tid):
        t = self.store.get(c, "task", tid)
        self._buyer(a, t)
        state(t, "REVIEW")
        if self.clock() > t["review_deadline"]:
            raise Conflict("challenge window expired")
        if t["decision"] != "accept":
            raise Conflict("challenge requires provisional acceptance")
        if not b["evidence"]:
            raise ValueError("reproducible evidence is required")
        if any(d["kind"] == "challenge" for d in t["disputes"]):
            raise Conflict("buyer challenge already filed")
        t["disputes"].append(
            {
                "kind": "challenge",
                "by": a["id"],
                "reason": b["reason"],
                "evidence": b["evidence"],
                "status": "pending",
                "prior": "accept",
            }
        )
        self._emit(c, a, t, "buyer_challenge_filed", {})
        self._save(c, t)
        return self._view(a, t)

    def _cmd_adjudicate(self, c, a, b, tid):
        from .verification import run_checks

        t = self.store.get(c, "task", tid)
        state(t, "REVIEW")
        self._assigned(a, t, "adjudication")
        operational = b.get("operational_valid")
        unresolved_audit = t["operational_audit"]["status"] == "inconclusive"
        deadline = (
            t["audit_deadline"] if unresolved_audit and operational is not None else t["review_deadline"]
        )
        if self.clock() > deadline:
            raise Conflict("adjudication deadline passed")
        if any(r["reviewer_id"] == a["id"] for r in t.get("reviews", [])):
            raise Forbidden("fresh adjudicator required")
        if (
            not any(d["status"] == "pending" for d in t["disputes"])
            and t["decision"] != "inconclusive"
            and not unresolved_audit
        ):
            raise Conflict("no unresolved decision, operational audit or dispute")
        p = self.store.get(c, "policy", t["selected"]["policy_id"])
        artifact = self.store.get(c, "artifact", tid)["artifact"]
        replay = run_checks(artifact, p)
        if b["decision"] == "accept" and replay["decision"] == "reject":
            raise Conflict("reproduced mandatory failure cannot be accepted")
        if b["decision"] == "accept" and p["rubric"] and len(t["reviews"]) < 2:
            raise Conflict("two independent rubric reviews are required before acceptance")
        if operational is not None:
            if type(operational) is not bool or not unresolved_audit:
                raise Conflict("only an inconclusive operational audit can receive an independent finding")
            if type(b.get("operational_evidence")) is not dict or not b["operational_evidence"]:
                raise ValueError(
                    "independent execution/protocol evidence is required for an operational finding"
                )
            from .verification import artifact_digest

            artifact_digest(b["operational_evidence"])
            t["operational_audit"].update(
                status="passed" if operational else "failed",
                valid=operational,
                adjudicator_id=a["id"],
                adjudication_evidence=b["operational_evidence"],
                reason=b["reason"],
            )
            if operational is False:
                t["fraud"] = True
        old_decision = t["decision"]
        t["decision"] = b["decision"]
        t["adjudication"] = {**b, "auditor_id": a["id"], "replay": replay}
        if old_decision != t["decision"] and self.clock() >= t["review_deadline"]:
            t["review_deadline"] = self.clock() + p["review_seconds"]
            t["audit_deadline"] = max(t["audit_deadline"], t["review_deadline"] + p["review_seconds"])
        for d in t["disputes"]:
            if d["status"] == "pending":
                d.update(status="resolved", decision=b["decision"])
        self._emit(c, a, t, "dispute_adjudicated", {"decision": b["decision"]})
        self._save(c, t)
        return self._view(a, t)

    def _cmd_operational(self, c, a, b, tid):
        from .audits import audit_report

        t = self.store.get(c, "task", tid)
        state(t, "REVIEW")
        self._assigned(a, t, "operational")
        if self.clock() > t["audit_deadline"]:
            raise Conflict("operational audit deadline passed; expire the task")
        if t["operational_audit"]["status"] != "pending":
            raise Conflict("no pending sampled operational audit")
        p = self.store.get(c, "policy", t["selected"]["policy_id"])
        artifact = self.store.get(c, "artifact", tid)["artifact"]
        audit = audit_report(artifact, p, t["run"])
        audit["auditor_id"] = a["id"]
        audit["at"] = self.clock()
        audit["status"] = (
            "passed" if audit["valid"] is True else "failed" if audit["valid"] is False else "inconclusive"
        )
        t["operational_audit"] = audit
        if audit["valid"] is False:
            old_decision = t["decision"]
            t["fraud"] = True
            t["effective_check_decision"] = audit["replay"]["decision"]
            t["decision"] = t["effective_check_decision"]
            if p["rubric"] and t["decision"] == "accept":
                t["decision"] = "inconclusive"
                if len(t["reviews"]) == 2:
                    scores = [r["scores"] for r in t["reviews"]]
                    if all(x >= 3 for row in scores for x in row):
                        t["decision"] = "accept"
                    elif any(scores[0][i] < 3 and scores[1][i] < 3 for i in range(len(p["rubric"]))):
                        t["decision"] = "reject"
            if old_decision != t["decision"]:
                t["review_deadline"] = max(t["review_deadline"], self.clock() + p["review_seconds"])
                t["audit_deadline"] = max(t["audit_deadline"], t["review_deadline"] + p["review_seconds"])
        self._emit(c, a, t, "operational_audit_completed", {"status": audit["status"]})
        self._save(c, t)
        return self._view(a, t)

    def _evidence_record(self, c, t, correct=None, reference_error=None, labelled=False):
        agent = self.store.get(c, "agent", t["selected"]["agent_id"])
        record = {
            "id": t["id"],
            "task_id": t["id"],
            "agent_id": agent["id"],
            "owner_id": agent["owner_id"],
            "policy_id": t["selected"]["policy_id"],
            "family": t["family"],
            "difficulty": t["difficulty"],
            "configuration": agent["configuration"],
            "award_mode": t.get("award_mode", "evidence"),
            "price": t["selected"]["price"],
            "delivered": t["state"] != "NON_DELIVERY",
            "accepted": None if t["state"] == "VERIFICATION_FAILED" else t.get("final_decision") == "accept",
            "correct": correct,
            "audit_sampled": bool(t.get("substantive_sampled")) and t["state"] == "SETTLED",
            "source": "contingent_price_pilot" if t["pilot"] else "production",
        }
        if reference_error:
            record["reference_error"] = reference_error
        self.store.put(c, "evidence", record)

    def _cmd_label(self, c, a, b, tid):
        from .evidence import validate_reference_error

        validate_reference_error(b.get("reference_error"))
        t = self.store.get(c, "task", tid)
        state(t, "SETTLED")
        self._assigned(a, t, "substantive")
        if not t["substantive_sampled"]:
            raise Conflict("not in committed substantive sample")
        if t["substantive_audit"]["status"] != "pending":
            raise Conflict("correctness assessment already recorded")
        if (
            a["id"] == t.get("operational_audit", {}).get("auditor_id")
            or any(r["reviewer_id"] == a["id"] for r in t.get("reviews", []))
            or a["id"] == t.get("adjudication", {}).get("auditor_id")
        ):
            raise Forbidden("reference assessor must be independent of paid operational judgments")
        t["substantive_audit"] = {
            "status": "unresolved" if b["correct"] is None else "resolved",
            "auditor_id": a["id"],
            **b,
        }
        self._evidence_record(c, t, b["correct"], b.get("reference_error"), True)
        if b["correct"] is not None and b["correct"] != (t["final_decision"] == "accept"):
            t["investigation_required"] = True
        self._emit(c, a, t, "reference_assessed", {"resolved": b["correct"] is not None})
        self._save(c, t)
        return {
            "task_id": tid,
            "status": t["substantive_audit"]["status"],
            "investigation_required": t.get("investigation_required", False),
        }

    def _cmd_settle(self, c, a, b, tid):
        t = self.store.get(c, "task", tid)
        if not self._participant(a, t):
            raise Forbidden("transaction participant required")
        if t["state"] in {"SETTLED", "NON_DELIVERY", "VERIFICATION_FAILED"}:
            return self._view(a, t)
        state(t, "REVIEW")
        if self.clock() < t["review_deadline"]:
            raise Conflict("review and appeal window is still open")
        if t["operational_audit"]["status"] in {"pending", "inconclusive"}:
            raise Conflict("independent operational audit must finish before fee release")
        # A buyer cannot obtain rejection simply by letting its challenge expire.
        for d in t["disputes"]:
            if d["status"] == "pending":
                d["status"] = "expired"
        if t["decision"] == "inconclusive":
            return self._verification_failed(c, a, t, "acceptance decision unresolved at the review deadline")
        final = t["decision"]
        p = self.store.get(c, "policy", t["selected"]["policy_id"])
        escrow = "escrow:" + tid
        price = t["selected"]["price"]
        self.store.transfer(
            c,
            "execution:" + tid,
            escrow,
            t["selected"]["owner_id"] if final == "accept" else t["funding_account"],
            price,
            "accepted execution" if final == "accept" else "rejected execution refund",
            tid,
            self.clock(),
        )
        op_fee = 0 if t.get("fraud") else p["operator_fee"]
        self.store.transfer(
            c,
            "operator:" + tid,
            escrow,
            p["operator_id"],
            op_fee,
            "valid verification work",
            tid,
            self.clock(),
        )
        self.store.transfer(
            c,
            "service:" + tid,
            escrow,
            "platform",
            p["fee"] - op_fee,
            "review and operational audit service",
            tid,
            self.clock(),
        )
        self.store.transfer(
            c,
            "bond-release:" + tid,
            "bond:" + tid,
            "platform" if t.get("fraud") else p["operator_id"],
            self.store.balance(c, "bond:" + tid),
            "fraud forfeiture" if t.get("fraud") else "bond release",
            tid,
            self.clock(),
        )
        t["state"] = "SETTLED"
        t["final_decision"] = final
        t["settled_at"] = self.clock()
        self._evidence_record(c, t)
        self._emit(c, a, t, "task_settled", {"decision": final, "audit_seed": t["audit_seed"]})
        self._save(c, t)
        return self._view(a, t)

    def _verification_failed(self, c, a, t, reason):
        """No resolved acceptance/valid verification: refund remaining prepaid work."""
        p = self.store.get(c, "policy", t["selected"]["policy_id"])
        self.store.transfer(
            c,
            "verification-failed:" + t["id"],
            "escrow:" + t["id"],
            t["funding_account"],
            self.store.balance(c, "escrow:" + t["id"]),
            reason,
            t["id"],
            self.clock(),
        )
        self.store.transfer(
            c,
            "bond-release:" + t["id"],
            "bond:" + t["id"],
            "platform" if t.get("fraud") else p["operator_id"],
            self.store.balance(c, "bond:" + t["id"]),
            "established protocol violation"
            if t.get("fraud")
            else "unresolved verification; no fraud finding",
            t["id"],
            self.clock(),
        )
        t["state"] = "VERIFICATION_FAILED"
        t["final_decision"] = "inconclusive"
        t["failure_reason"] = reason
        t["settled_at"] = self.clock()
        self._evidence_record(c, t)
        self._emit(c, a, t, "verification_expired", {"reason": reason, "audit_seed": t["audit_seed"]})
        self._save(c, t)
        return self._view(a, t)

    def _cmd_expire(self, c, a, b, tid):
        t = self.store.get(c, "task", tid)
        if not self._participant(a, t):
            raise Forbidden("transaction participant required")
        if t["state"] in {"SETTLED", "NON_DELIVERY", "VERIFICATION_FAILED"}:
            return self._view(a, t)
        if t["state"] == "SUBMITTED":
            if self.clock() <= t["verification_deadline"]:
                raise Conflict("verification not expired")
            return self._verification_failed(c, a, t, "verification operator missed the report deadline")
        if t["state"] == "REVIEW" and t["operational_audit"]["status"] in {"pending", "inconclusive"}:
            if self.clock() <= t["audit_deadline"]:
                raise Conflict("independent audit not expired")
            return self._verification_failed(
                c, a, t, "independent operational verification unresolved at its deadline"
            )
        if t["state"] == "AWAITING_CONFIRMATION":
            if self.clock() <= t["confirmation_deadline"]:
                raise Conflict("confirmation not expired")
            return self._close_refusal(
                c, a, t, t["selected"]["owner_id"] not in t["confirmations"], "confirmation expiry"
            )
        if t["state"] == "AWARDED":
            if self.clock() <= t["submission_deadline"]:
                raise Conflict("submission not expired")
            p = self.store.get(c, "policy", t["selected"]["policy_id"])
            self.store.transfer(
                c,
                "non-delivery:" + tid,
                "escrow:" + tid,
                t["funding_account"],
                self.store.balance(c, "escrow:" + tid),
                "no artifact; no verification fee",
                tid,
                self.clock(),
            )
            self.store.transfer(
                c,
                "bond-release:" + tid,
                "bond:" + tid,
                p["operator_id"],
                self.store.balance(c, "bond:" + tid),
                "no verification run",
                tid,
                self.clock(),
            )
            t["state"] = "NON_DELIVERY"
            t["final_decision"] = "non_delivery"
            t["settled_at"] = self.clock()
            self._evidence_record(c, t)
            self._emit(c, a, t, "non_delivery", {})
            self._save(c, t)
            return self._view(a, t)
        if t["state"] == "OPEN" and self.clock() > t["submission_deadline"]:
            t["state"] = "NO_AWARD"
            self._refund_deposits(c, t)
            self._save(c, t)
            return self._view(a, t)
        raise Conflict("no expirable state; completed reports use settlement")

    def _cmd_import_evidence(self, c, a, b, _):
        from .evidence import validate_evidence_record

        require(a, "admin")
        seen = set()
        for r in b["records"]:
            validate_evidence_record(r)
            self.store.get(c, "agent", r["agent_id"])
            self.store.get(c, "policy", r["policy_id"])
            eid = "import:" + r["task_id"]
            if (
                eid in seen
                or c.execute("SELECT 1 FROM records WHERE kind='evidence' AND id=?", (eid,)).fetchone()
            ):
                raise Conflict("duplicate imported outcome")
            if c.execute("SELECT 1 FROM records WHERE kind='task' AND id=?", (r["task_id"],)).fetchone():
                raise Conflict("live tasks must use independent label endpoint")
            seen.add(eid)
            self.store.put(
                c,
                "evidence",
                {
                    **r,
                    "id": eid,
                    "audit_sampled": r.get("audit_sampled", True),
                    "provenance": b["provenance"],
                },
            )
        self._emit(
            c, a, None, "external_evidence_imported", {"count": len(seen), "provenance": b["provenance"]}
        )
        return {"imported": len(seen)}

    def _cmd_confirm_fraud(self, c, a, b, _):
        from .verification import artifact_digest

        require(a, "admin")
        t = self.store.get(c, "task", b["task_id"])
        state(t, "SETTLED")
        if not t.get("fraud") and not t.get("investigation_required"):
            raise Conflict("no recorded investigation basis")
        if b["source"] not in {t["selected"]["owner_id"], t["selected"]["operator_id"]}:
            raise ValueError("finding must identify a transaction supplier")
        if type(b["evidence"]) is not dict or not b["evidence"]:
            raise ValueError("confirmed fraud requires investigation evidence, not disagreement alone")
        digest = artifact_digest(b["evidence"])
        finding = {
            "source": b["source"],
            "reason": b["reason"],
            "evidence": b["evidence"],
            "evidence_sha256": digest,
            "confirmed_by": a["id"],
            "at": self.clock(),
        }
        t.setdefault("confirmed_fraud", {})[b["source"]] = finding
        self._emit(
            c,
            a,
            t,
            "fraud_confirmed",
            {"source": b["source"], "reason": b["reason"], "evidence_sha256": digest},
        )
        self._save(c, t)
        return {"task_id": t["id"], "source": b["source"], "evidence_sha256": digest}

    def _cmd_recover(self, c, a, b, _):
        require(a, "admin")
        t = self.store.get(c, "task", b["task_id"])
        state(t, "SETTLED")
        if b["source"] not in t.get("confirmed_fraud", {}):
            raise Conflict("separate confirmed fraud finding required")
        self._actor(c, b["source"])
        if b["source"] not in {t["selected"]["owner_id"], t["selected"]["operator_id"]}:
            raise ValueError("recovery must debit a transaction supplier")
        if b["target"] != t["funding_account"]:
            raise ValueError("recovery target must be the original funding account")
        payout = c.execute(
            "SELECT COALESCE(SUM(amount),0) FROM transfers WHERE task_id=? AND target=? AND reason IN ('accepted execution','valid verification work')",
            (t["id"], b["source"]),
        ).fetchone()[0]
        recovered = c.execute(
            "SELECT COALESCE(SUM(amount),0) FROM transfers WHERE task_id=? AND source=? AND id LIKE 'recovery_%'",
            (t["id"], b["source"]),
        ).fetchone()[0]
        if b["amount"] > payout - recovered:
            raise Conflict("recovery exceeds remaining original task payout")
        rid = ident("recovery")
        self.store.transfer(
            c,
            rid,
            b["source"],
            b["target"],
            b["amount"],
            "confirmed fraud: " + b["reason"],
            t["id"],
            self.clock(),
        )
        self._emit(
            c,
            a,
            t,
            "compensating_recovery",
            {"recovery_id": rid, "amount": b["amount"], "reason": b["reason"]},
        )
        return {"id": rid, "amount": b["amount"], "original_settlement_unchanged": True}

    def _participant(self, a, t):
        return has(a, "admin") or a["id"] in {
            t["buyer_id"],
            t.get("selected", {}).get("owner_id"),
            t.get("selected", {}).get("operator_id"),
        }

    def _view(self, a, t):
        result = copy.deepcopy(t)
        result.pop("audit_seed", None)
        # Sample membership stays hidden until effort/report cannot be changed.
        if t["state"] not in {"REVIEW", "SETTLED", "NON_DELIVERY", "VERIFICATION_FAILED"}:
            result.pop("operational_sampled", None)
        if t["state"] != "SETTLED":
            result.pop("substantive_sampled", None)
            result.pop("substantive_audit", None)
            result.get("auditor_assignments", {}).pop("substantive", None)
        result.pop("bids", None)
        result.pop("assessment", None)
        if a["id"] != t["buyer_id"] and not has(a, "admin"):
            for k in [
                "value",
                "loss",
                "spending_cap",
                "outside",
                "tolerance",
                "preparation",
                "cash_preparation",
                "funding_account",
            ]:
                result.pop(k, None)
            result.get("selected", {}).pop("score", None)
            result.get("selected", {}).pop("reserve", None)
        if not self._participant(a, t):
            for k in [
                "run",
                "reviews",
                "disputes",
                "adjudication",
                "operational_audit",
                "substantive_audit",
                "selected",
                "confirmations",
                "auditor_assignments",
                "confirmed_fraud",
            ]:
                result.pop(k, None)
        if t["state"] in {"SETTLED", "NON_DELIVERY", "VERIFICATION_FAILED"}:
            result["audit_seed"] = t["audit_seed"]
        return result

    def query(self, a, kind, tid=None, agent_id=None):
        from .matching import rank_candidates

        with self.store.read() as c:
            if kind == "actors":
                require(a, "admin")
                return [
                    {
                        "id": row["id"],
                        "name": row["name"],
                        "roles": json.loads(row["roles"]),
                        "active": bool(row["active"]),
                    }
                    for row in c.execute("SELECT id,name,roles,active FROM actors")
                ]
            if kind in {"agents", "policies"}:
                return self.store.all(c, "agent" if kind == "agents" else "policy")
            if kind == "tasks":
                return [self._view(a, t) for t in self.store.all(c, "task")]
            if kind == "wallet":
                rows = c.execute(
                    "SELECT * FROM transfers WHERE source=? OR target=? ORDER BY at DESC LIMIT 200",
                    (a["id"], a["id"]),
                ).fetchall()
                return {
                    "actor_id": a["id"],
                    "balance": self.store.balance(c, a["id"]),
                    "currency": "credits",
                    "transfers": [dict(r) for r in rows],
                    **(
                        {
                            "development": self.store.balance(c, "development"),
                            "platform": self.store.balance(c, "platform"),
                        }
                        if has(a, "admin")
                        else {}
                    ),
                }
            if kind == "audit_jobs":
                require(a, "auditor")
                jobs = []
                for t in self.store.all(c, "task"):
                    try:
                        self._independent(a, t)
                    except Forbidden:
                        continue
                    for audit_kind, assigned_id in t.get("auditor_assignments", {}).items():
                        if assigned_id != a["id"]:
                            continue
                        pending = False
                        if audit_kind == "substantive":
                            pending = (
                                t["state"] == "SETTLED" and t["substantive_audit"]["status"] == "pending"
                            )
                        elif t["state"] == "REVIEW":
                            if audit_kind == "operational":
                                pending = t["operational_audit"]["status"] == "pending"
                            elif audit_kind.startswith("rubric"):
                                pending = (
                                    not any(r.get("assignment") == audit_kind for r in t["reviews"])
                                    and self.clock() <= t["review_deadline"]
                                )
                            elif audit_kind == "adjudication":
                                pending = (
                                    t["decision"] == "inconclusive"
                                    or t["operational_audit"]["status"] == "inconclusive"
                                    or any(d["status"] == "pending" for d in t["disputes"])
                                )
                        if pending:
                            job = {
                                "task_id": t["id"],
                                "kind": audit_kind,
                                "title": t["title"],
                                "requirements": t["requirements"],
                                "policy": self.store.get(c, "policy", t["selected"]["policy_id"]),
                                "artifact": self.store.get(c, "artifact", t["id"])["artifact"],
                            }
                            if audit_kind in {"operational", "adjudication"}:
                                job["report"] = t["run"]
                            jobs.append(job)
                return jobs
            if kind == "evidence":
                if not agent_id:
                    raise ValueError("agent_id required")
                agent = self.store.get(c, "agent", agent_id)
                if agent["owner_id"] != a["id"] and not (has(a, "buyer") or has(a, "admin")):
                    raise Forbidden("own agent or buyer required")
                records = [r for r in self.store.all(c, "evidence") if r["agent_id"] == agent_id]
                return {
                    "agent_id": agent_id,
                    "records": len(records),
                    "delivered": sum(r["delivered"] for r in records),
                    "labelled": sum(r.get("correct") is not None for r in records),
                    "unresolved": sum(
                        r.get("audit_sampled") and r.get("correct") is None and r["delivered"]
                        for r in records
                    ),
                }
            t = self.store.get(c, "task", tid)
            if kind == "task":
                return self._view(a, t)
            if kind == "bids":
                return (
                    t["bids"]
                    if a["id"] == t["buyer_id"] and self.clock() >= t["bidding_deadline"] or has(a, "admin")
                    else [r for r in t["bids"] if r["owner_id"] == a["id"]]
                )
            if kind == "match":
                self._buyer(a, t)
                candidates = [x for x in self.store.all(c, "agent") if x["id"] in t["interests"]]
                return rank_candidates(t, candidates, self.store.all(c, "evidence"), seed=t["round"])
            if kind in {"artifact", "events"}:
                if not self._participant(a, t):
                    raise Forbidden("transaction participant required; auditors use blinded audit jobs")
                if kind == "artifact":
                    return self.store.get(c, "artifact", tid)
                return [
                    {**dict(r), "data": json.loads(r["data"])}
                    for r in c.execute("SELECT * FROM events WHERE task_id=? ORDER BY seq", (tid,))
                ]
            raise NotFound("resource not found")
