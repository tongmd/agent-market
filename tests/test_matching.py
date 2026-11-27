import pytest

from agent_market.matching import rank_candidates


TASK = dict(
    family="repair",
    difficulty="standard",
    tools=["python"],
    title="Repair payment retries",
    description="Fix duplicate ledger transfers",
    policy_ids=["policy"],
)


def agent(identifier, owner=None, **changes):
    result = dict(
        id=identifier,
        owner_id=owner or identifier,
        family="repair",
        configuration="v1",
        skills=["payment", "ledger"],
        tools=["python"],
        description="payment retries",
        active=True,
    )
    return {**result, **changes}


def history(identifier, correct=10):
    return [
        dict(
            task_id=f"{identifier}-{i}",
            agent_id=identifier,
            policy_id="policy",
            family="repair",
            difficulty="standard",
            configuration="v1",
            source="production",
            price=30,
            delivered=True,
            accepted=i < correct,
            correct=i < correct,
            audit_sampled=True,
        )
        for i in range(12)
    ]


def test_filters_required_tools_family_activity_and_skills_before_ranking():
    agents = [
        agent("good"),
        agent("inactive", active=False),
        agent("tools", tools=[]),
        agent("family", family="marketing"),
        agent("skills", skills=[]),
    ]
    result = rank_candidates({**TASK, "required_skills": ["ledger"]}, agents, [], exploration=10)
    assert result["qualification"] == ["good"]
    assert all(not result["scores"][name]["eligible"] for name in ["inactive", "tools", "family", "skills"])


def test_supported_production_ranks_quality_and_owner_deduplicates_both_lists():
    agents = [agent("good"), agent("bad"), agent("copy", owner="good"), agent("new")]
    records = history("good", 12) + history("copy", 12) + history("bad", 2)
    result = rank_candidates(TASK, agents, records, limit=1, exploration=10, seed=7)
    assert result["production"] in [["copy"], ["good"]]
    assert set(result["qualification"]) == {"bad", "new"}
    selected = result["production"] + result["qualification"]
    owners = [next(a["owner_id"] for a in agents if a["id"] == identifier) for identifier in selected]
    assert len(owners) == len(set(owners))
    assert result["qualification_requires_funding"] is True


def test_seed_and_input_order_do_not_change_exploration():
    agents = [agent(str(i)) for i in range(20)]
    result = rank_candidates(TASK, agents, [], limit=0, exploration=6, seed=123)
    shuffled = rank_candidates(TASK, list(reversed(agents)), [], limit=0, exploration=6, seed=123)
    assert result["qualification"] == shuffled["qualification"]
    assert len(result["qualification"]) == 6
    assert (
        rank_candidates(TASK, agents, [], limit=0, exploration=6, seed=124)["qualification"]
        != result["qualification"]
    )


def test_keyword_rich_unsupported_sibling_cannot_hide_supported_executor():
    profiles = [
        agent("supported", owner="same", description="", skills=[]),
        agent("cold-start", owner="same", description=TASK["title"] + TASK["description"]),
    ]
    result = rank_candidates(TASK, profiles, history("supported", 0))
    assert result["production"] == ["supported"]
    assert result["qualification"] == []


def test_adding_clones_does_not_buy_additional_owner_lottery_entries():
    agents = [agent("original", owner="same"), agent("second"), agent("third")]
    clones = [agent(f"z-clone-{i}", owner="same") for i in range(50)]
    for seed in range(20):
        baseline = rank_candidates(TASK, agents, [], exploration=1, seed=seed)
        extra = rank_candidates(TASK, agents + clones, [], exploration=1, seed=seed)
        assert baseline["qualification"] == extra["qualification"]


def test_wrong_policy_configuration_and_price_do_not_support_production():
    profiles = [agent("a"), agent("b", configuration="v2"), agent("c")]
    records = [dict(r, policy_id="other") for r in history("a")] + history("b") + history("c")
    result = rank_candidates({**TASK, "price_band": [10, 20]}, profiles, records, exploration=3)
    assert result["production"] == []
    assert set(result["qualification"]) == {"a", "b", "c"}


def test_provided_similarity_is_explicit_hook_without_network_calls():
    profiles = [agent("a"), agent("b")]
    result = rank_candidates(
        {**TASK, "similarity": {"a": 0.0, "b": 1.0}},
        profiles,
        history("a") + history("b"),
        limit=1,
        exploration=0,
    )
    assert result["production"] == ["b"]
    assert result["retrieval"] == "provided_similarity"


def test_verification_failure_moves_previously_supported_owner_to_qualification():
    records = history("a")
    records.append({**records[0], "task_id": "outage", "accepted": None, "correct": None})
    result = rank_candidates(TASK, [agent("a")], records, exploration=1)
    assert result["production"] == []
    assert result["qualification"] == ["a"]


def test_invalid_owner_duplicate_identifier_and_negative_limit_rejected():
    with pytest.raises(ValueError, match="owner"):
        rank_candidates(TASK, [agent("a", owner_id="")], [])
    with pytest.raises(ValueError, match="unique"):
        rank_candidates(TASK, [agent("a"), agent("a")], [])
    with pytest.raises(ValueError, match="limit"):
        rank_candidates(TASK, [], [], limit=-1)
