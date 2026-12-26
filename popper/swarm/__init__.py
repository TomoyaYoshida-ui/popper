"""M10 5-Role Research Swarm Protocol, Hash-Chained Debate Store & Adjudication Gate."""
from __future__ import annotations

from .adjudicator import AdjudicationGate
from .protocol import (
    ADJUDICATION_OUTCOMES,
    SWARM_ROLES,
    SWARM_SCHEMA_VERSION,
    AdjudicationDecision,
    EngineerEnvelope,
    ScoutEnvelope,
    SkepticEnvelope,
    StatisticianEnvelope,
    SwarmEnvelope,
    TheoristEnvelope,
    make_decision_id,
    make_envelope_id,
)
from .queue_store import SwarmDebateStore

__all__ = [
    "ADJUDICATION_OUTCOMES",
    "SWARM_ROLES",
    "SWARM_SCHEMA_VERSION",
    "AdjudicationDecision",
    "AdjudicationGate",
    "EngineerEnvelope",
    "ScoutEnvelope",
    "SkepticEnvelope",
    "StatisticianEnvelope",
    "SwarmDebateStore",
    "SwarmEnvelope",
    "TheoristEnvelope",
    "make_decision_id",
    "make_envelope_id",
]
