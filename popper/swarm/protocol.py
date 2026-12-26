"""Typed Pydantic envelopes and adjudication decision models for M10 5-role research swarm."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..core import digest

SWARM_SCHEMA_VERSION = "popper.research-swarm/v1"
SWARM_ROLES = ("scout", "theorist", "engineer", "skeptic", "statistician")
ADJUDICATION_OUTCOMES = (
    "approved_for_dev",
    "needs_revision",
    "blocked_by_skeptic",
    "rejected_budget",
    "abstained",
)


def make_envelope_id(role: str, round_idx: int, payload: Any) -> str:
    prefix = role.upper()[:4]
    return f"ENV-{prefix}-R{round_idx}-" + digest({"role": role, "round_idx": round_idx, "payload": payload})[:14]


def make_decision_id(proposal_id: str, round_idx: int, outcome: str) -> str:
    return f"ADJ-R{round_idx}-" + digest({
        "proposal_id": proposal_id,
        "round_idx": round_idx,
        "outcome": outcome,
    })[:14]


class _SwarmBaseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class ScoutEnvelope(_SwarmBaseModel):
    """Untrusted literature-scout proposal anchored to M8 verified claims/spans."""

    envelope_id: str = Field(min_length=1)
    role: Literal["scout"] = "scout"
    round_idx: int = Field(ge=1)
    topic: str = ""
    gap_ids: list[str] = Field(default_factory=list)
    claim_ids: list[str] = Field(default_factory=list)
    contradiction_ids: list[str] = Field(default_factory=list)
    ft_ids: list[str] = Field(default_factory=list)
    span_sha256s: list[str] = Field(default_factory=list)
    summary: str = Field(min_length=1)


class TheoristEnvelope(_SwarmBaseModel):
    """Untrusted theorist hypothesis & falsifiable prediction proposal."""

    envelope_id: str = Field(min_length=1)
    role: Literal["theorist"] = "theorist"
    round_idx: int = Field(ge=1)
    scout_envelope_id: str = Field(min_length=1)
    hypothesis_id: str = Field(min_length=1)
    statement: str = Field(min_length=1)
    mechanism_sketch: str = Field(min_length=1)
    falsification_criteria: str = Field(default="")
    predictions: list[dict[str, Any] | str] = Field(default_factory=list)
    discriminating_baselines: list[str] = Field(default_factory=list)
    null_control_plan: str = Field(default="")
    charter_id: str | None = None


class EngineerEnvelope(_SwarmBaseModel):
    """Untrusted engineer implementation plan & M9 pre-flight check report."""

    envelope_id: str = Field(min_length=1)
    role: Literal["engineer"] = "engineer"
    round_idx: int = Field(ge=1)
    theorist_envelope_id: str = Field(min_length=1)
    patch_set_dict: dict[str, Any] = Field(default_factory=dict)
    target_files: list[str] = Field(default_factory=list)
    preflight_ok: bool = False
    protected_path_violations: list[str] = Field(default_factory=list)
    notes: str = ""


class SkepticEnvelope(_SwarmBaseModel):
    """Active red-team skeptic audit envelope with blocking authority."""

    envelope_id: str = Field(min_length=1)
    role: Literal["skeptic"] = "skeptic"
    round_idx: int = Field(ge=1)
    target_envelope_id: str = Field(min_length=1)
    verdict: Literal["approve", "challenge", "block"]
    severity: Literal["info", "warning", "blocking"]
    check_kind: Literal[
        "leakage_probe",
        "missing_negative_control",
        "overclaim",
        "ungrounded_citation",
        "confounder",
        "policy_violation",
        "clear",
    ]
    findings: list[str] = Field(default_factory=list)
    required_remediation: list[str] = Field(default_factory=list)


class StatisticianEnvelope(_SwarmBaseModel):
    """Statistician multiplicity & dev-budget envelope."""

    envelope_id: str = Field(min_length=1)
    role: Literal["statistician"] = "statistician"
    round_idx: int = Field(ge=1)
    target_envelope_id: str = Field(min_length=1)
    approved: bool
    dev_runs_planned: int = Field(ge=0)
    dev_runs_remaining: int = Field(ge=0)
    multiplicity_m_after: int = Field(ge=0)
    tau_eff: float
    null_control_verified: bool
    reason: str = Field(min_length=1)


class AdjudicationDecision(_SwarmBaseModel):
    """Deterministic single-authority adjudication record; never unlocks confirmation."""

    decision_id: str = Field(min_length=1)
    proposal_id: str = Field(min_length=1)
    round_idx: int = Field(ge=1)
    outcome: Literal[
        "approved_for_dev",
        "needs_revision",
        "blocked_by_skeptic",
        "rejected_budget",
        "abstained",
    ]
    reasons: list[str] = Field(default_factory=list)
    blocking_skeptic_ids: list[str] = Field(default_factory=list)
    statistician_envelope_id: str | None = None
    authority_boundary: Literal["single_scientific_authority"] = "single_scientific_authority"
    confirmation_unlocked: Literal[False] = False
    schema_version: str = SWARM_SCHEMA_VERSION


SwarmEnvelope = (
    ScoutEnvelope
    | TheoristEnvelope
    | EngineerEnvelope
    | SkepticEnvelope
    | StatisticianEnvelope
)


__all__ = [
    "ADJUDICATION_OUTCOMES",
    "SWARM_ROLES",
    "SWARM_SCHEMA_VERSION",
    "AdjudicationDecision",
    "EngineerEnvelope",
    "ScoutEnvelope",
    "SkepticEnvelope",
    "StatisticianEnvelope",
    "SwarmEnvelope",
    "TheoristEnvelope",
    "make_decision_id",
    "make_envelope_id",
]
