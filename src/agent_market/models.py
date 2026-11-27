"""Bounded API inputs. Prices are integer credits, timestamps are UTC Unix seconds."""

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

Money = int


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class ActorInput(Input):
    name: str = Field(min_length=1, max_length=100)
    roles: list[Literal["admin", "buyer", "owner", "operator", "auditor"]] = Field(min_length=1, max_length=5)


class FundInput(Input):
    actor_id: str
    amount: int = Field(gt=0, le=10**12)


class BudgetInput(Input):
    amount: int = Field(gt=0, le=10**12)


class AgentInput(Input):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=10000)
    skills: list[str] = Field(default_factory=list, max_length=100)
    tools: list[str] = Field(default_factory=list, max_length=100)
    family: str = Field(min_length=1, max_length=100)
    configuration: str = Field(default="v1", min_length=1, max_length=100)
    active: bool = True


class RegisterInput(Input):
    name: str = Field(min_length=1, max_length=100)
    agent: AgentInput | None = None

    @model_validator(mode="after")
    def meaningful_name(self):
        if not self.name.strip():
            raise ValueError("name cannot be blank")
        self.name = self.name.strip()
        return self


class PolicyInput(Input):
    name: str = Field(min_length=1, max_length=100)
    operator_id: str
    fee: int = Field(ge=0, le=10**9)
    operator_fee: int = Field(ge=0, le=10**9)
    bond: int = Field(ge=0, le=10**12)
    audit_rate: float = Field(default=1, ge=0, le=1)
    substantive_rate: float = Field(default=1, ge=0, le=1)
    review_seconds: int = Field(default=60, ge=1, le=86400 * 7)
    checks: list[dict[str, Any]] = Field(min_length=1, max_length=100)
    rubric: list[str] = Field(default_factory=list, max_length=20)
    price_bands: list[list[int]] = Field(default_factory=list, max_length=50)
    price_band_reason: str = Field(default="", max_length=10000)
    admission_reason: str = Field(min_length=10, max_length=10000)

    @model_validator(mode="after")
    def valid_fee(self):
        if self.operator_fee > self.fee:
            raise ValueError("operator fee exceeds all-in fee")
        for band in self.price_bands:
            if len(band) != 2 or band[0] < 0 or band[1] <= band[0]:
                raise ValueError("price bands need increasing nonnegative endpoints")
        if self.price_bands and len(self.price_band_reason) < 10:
            raise ValueError("price pooling requires a documented stability justification")
        ordered = sorted(self.price_bands)
        if any(a[1] > b[0] for a, b in zip(ordered, ordered[1:])):
            raise ValueError("overlapping price bands")
        return self


class TaskInput(Input):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=20000)
    family: str = Field(min_length=1, max_length=100)
    difficulty: str = Field(default="standard", max_length=100)
    tools: list[str] = Field(default_factory=list, max_length=100)
    requirements: list[str] = Field(min_length=1, max_length=100)
    value: int = Field(gt=0, le=10**12)
    loss: int = Field(ge=0, le=10**12)
    spending_cap: int = Field(gt=0, le=10**12)
    outside: float = Field(default=0, ge=0, le=10**12)
    preparation: int = Field(default=0, ge=0, le=10**9)
    cash_preparation: int = Field(default=0, ge=0, le=10**9)
    tolerance: float = Field(default=20, ge=0, le=10**12)
    policy_ids: list[str] = Field(min_length=1, max_length=20)
    bidding_deadline: float = Field(gt=0)
    submission_deadline: float = Field(gt=0)
    confirmation_seconds: int = Field(default=300, ge=1, le=86400)
    capacity_deposit: int = Field(default=0, ge=0, le=10**9)
    pilot: bool = False
    award_mode: Literal["evidence", "open"] = "evidence"

    @model_validator(mode="after")
    def deadlines(self):
        if self.pilot and self.award_mode != "evidence":
            raise ValueError("development pilots use the evidence award mode")
        if self.submission_deadline <= self.bidding_deadline:
            raise ValueError("submission must follow bidding")
        if self.cash_preparation > self.preparation:
            raise ValueError("cash preparation exceeds total preparation")
        if len(set(self.policy_ids)) != len(self.policy_ids):
            raise ValueError("duplicate policies")
        return self


class InterestInput(Input):
    agent_id: str


class Offer(Input):
    policy_id: str
    price: int = Field(ge=0, le=10**12)


class BidInput(Input):
    agent_id: str
    offers: list[Offer] = Field(min_length=1, max_length=20)


class SubmitInput(Input):
    artifact: dict[str, Any]


class VerifyInput(Input):
    report: dict[str, Any] | None = None


class ReasonInput(Input):
    reason: str = Field(min_length=5, max_length=10000)


class ChallengeInput(ReasonInput):
    evidence: dict[str, Any]


class ReviewInput(Input):
    scores: list[int] = Field(min_length=1, max_length=20)
    reason: str = Field(default="", max_length=10000)

    @model_validator(mode="after")
    def range(self):
        if any(isinstance(x, bool) or x < 0 or x > 4 for x in self.scores):
            raise ValueError("rubric scores range from0to4")
        return self


class AdjudicateInput(ReasonInput):
    decision: Literal["accept", "reject", "inconclusive"]
    operational_valid: bool | None = None
    operational_evidence: dict[str, Any] | None = None


class LabelInput(Input):
    correct: bool | None
    reference_error: dict[str, Any] | None = None
    reason: str = Field(default="", max_length=10000)


class ReopenInput(Input):
    bidding_deadline: float = Field(gt=0)
    submission_deadline: float = Field(gt=0)


class EvidenceImportInput(Input):
    provenance: str = Field(min_length=10, max_length=10000)
    records: list[dict[str, Any]] = Field(min_length=1, max_length=5000)


class RecoveryInput(ReasonInput):
    task_id: str
    source: str
    target: str
    amount: int = Field(gt=0, le=10**12)


class FraudInput(ReasonInput):
    task_id: str
    source: str
    evidence: dict[str, Any]


class AssignmentInput(ReasonInput):
    task_id: str
    kind: Literal["operational", "rubric_0", "rubric_1", "adjudication", "substantive"]
    auditor_id: str


class RotateKeyInput(Input):
    actor_id: str | None = None


class DeactivateInput(ReasonInput):
    actor_id: str
