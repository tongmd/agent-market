"""Owner-diverse retrieval and reproducible qualification invitations.

Matching invites candidates; it neither awards a contract nor spends money.
The service separately reserves a development budget before authorizing a
qualification task. Production awards still require complete price/policy
offers and the buyer's conservative utility test.
"""

from __future__ import annotations

import json
import random
import re

from .evidence import PRICE_SOURCES, estimate_evidence


def _tokens(value: object) -> set[str]:
    if not isinstance(value, str):
        value = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return set(re.findall(r"\w+", value.casefold()))


def rank_candidates(
    task: dict,
    agents: list[dict],
    records: list[dict],
    *,
    limit: int = 10,
    exploration: int = 2,
    seed: int = 0,
) -> dict:
    """Filter capabilities, rank supported agents, then sample distinct owners.

    An explicit ``task['similarity']`` mapping of agent IDs to normalized
    embedding scores can replace the offline lexical score. Embeddings are
    provided by the caller; this module performs no network access.

    The exploration mixture samples uniformly over remaining owners half the
    time, and uses independent-Beta posterior sampling otherwise. Established
    owners missed by the production shortlist remain eligible for exploration.
    Exact ties use stable IDs, so input ordering cannot manipulate selection.
    """
    for name, value in (("limit", limit), ("exploration", exploration), ("seed", seed)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a nonnegative integer")
    required_tools = set(task.get("tools", []))
    required_skills = set(task.get("required_skills", []))
    family = task.get("family")
    difficulty = task.get("difficulty", "standard")
    policy_ids = set(task.get("policy_ids", []))
    query = _tokens(" ".join(str(task.get(k, "")) for k in ("title", "description", "requirements")))
    query |= _tokens(list(required_tools | required_skills))
    supplied_similarity = task.get("similarity", {})
    scores, candidates, seen = {}, [], set()
    for agent in agents:
        identifier = agent.get("id")
        owner = agent.get("owner_id")
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            raise ValueError("agent IDs must be unique nonempty strings")
        if not isinstance(owner, str) or not owner:
            raise ValueError("each agent requires an owner_id for owner-level deduplication")
        seen.add(identifier)
        reasons = []
        if agent.get("active", True) is not True:
            reasons.append("inactive")
        if family is not None and agent.get("family") != family:
            reasons.append("family")
        if not required_tools.issubset(agent.get("tools", [])):
            reasons.append("tools")
        if not required_skills.issubset(agent.get("skills", [])):
            reasons.append("skills")
        if task.get("configuration") is not None and task["configuration"] != agent.get("configuration"):
            reasons.append("configuration")
        if reasons:
            scores[identifier] = {"eligible": False, "reasons": reasons}
            continue
        document = _tokens(" ".join(str(agent.get(k, "")) for k in ("description", "skills", "tools")))
        lexical = len(query & document) / max(1, len(query))
        if identifier in supplied_similarity:
            lexical = supplied_similarity[identifier]
            if isinstance(lexical, bool) or not isinstance(lexical, (int, float)) or not 0 <= lexical <= 1:
                raise ValueError("similarity scores must be finite numbers in [0, 1]")
        relevant = [
            r
            for r in records
            if r.get("agent_id") == identifier
            and r.get("source") in PRICE_SOURCES
            and (not policy_ids or r.get("policy_id") in policy_ids)
            and r.get("family") == agent.get("family")
            and r.get("configuration") == agent.get("configuration")
            and r.get("difficulty") == difficulty
        ]
        groups = {}
        for record in relevant:
            band = task.get("price_band", [record["price"], record["price"]])
            key = (record["policy_id"], *band)
            groups[key] = (record["policy_id"], band)
        estimates = [
            estimate_evidence(
                records,
                agent_id=identifier,
                policy_id=policy,
                family=agent["family"],
                difficulty=difficulty,
                configuration=agent["configuration"],
                price_band=band,
                seed=seed,
            )
            for policy, band in (groups[key] for key in sorted(groups))
        ]
        supported = [e for e in estimates if e["supported"]]

        def reliability(estimate: dict) -> float:
            return (1 - estimate["intervals"]["pi"][1]) * estimate["intervals"]["q"][0]

        best = max(supported, key=reliability) if supported else None
        lower = reliability(best) if best else 0.0
        score = 0.8 * lower + 0.2 * lexical
        scores[identifier] = {
            "eligible": True,
            "reasons": [],
            "owner_id": owner,
            "lexical": lexical,
            "delivery_quality_lower": lower,
            "score": score,
            "supported": bool(best),
            "support_group": best["group"] if best else None,
        }
        candidates.append(
            {"id": identifier, "owner": owner, "score": score, "estimate": best, "lexical": lexical}
        )
    # Pick each owner's strongest eligible profile before either selection
    # stage; registering many profiles cannot buy additional lottery tickets.
    # An unsupported sibling profile must not hide an owner's supported
    # executor merely by repeating more keywords in its description.
    candidates.sort(key=lambda c: (c["estimate"] is None, -c["score"], c["id"]))
    owner_representatives = {}
    for candidate in candidates:
        owner_representatives.setdefault(candidate["owner"], candidate)
    candidates = list(owner_representatives.values())
    production = [c for c in candidates if c["estimate"] is not None][:limit]
    production_owners = {c["owner"] for c in production}
    remaining = sorted(
        (c for c in candidates if c["owner"] not in production_owners), key=lambda c: c["owner"]
    )
    rng = random.Random(seed)
    qualification = []
    selections = []
    for _ in range(min(exploration, len(remaining))):
        if rng.random() < 0.5:
            selected = rng.choice(remaining)
            rule = "uniform_owner"
        else:

            def draw(candidate: dict) -> float:
                estimate = candidate["estimate"]
                if estimate is None or estimate["method"].startswith("reference_"):
                    return rng.random()
                counts = estimate["counts"]
                cells = counts["cells"]
                delivered = rng.betavariate(1 + counts["delivered"], 1 + counts["non_delivery"])
                correct = rng.betavariate(1 + sum(cells[1]), 1 + sum(cells[0]))
                return delivered * correct

            selected = max(remaining, key=draw)
            rule = "posterior_owner"
        remaining.remove(selected)
        qualification.append(selected)
        selections.append({"agent_id": selected["id"], "owner_id": selected["owner"], "rule": rule})
    return {
        "production": [c["id"] for c in production],
        "qualification": [c["id"] for c in qualification],
        "scores": scores,
        "exploration_selections": selections,
        "seed": seed,
        "qualification_requires_funding": True,
        "retrieval": "provided_similarity" if supplied_similarity else "offline_lexical",
    }
