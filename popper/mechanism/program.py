"""Typed causal/mechanistic program models with strict DAG validation (M11)."""
from __future__ import annotations

from collections import deque
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MECHANISM_SCHEMA_VERSION = "popper.mechanism-program/v1"


class _MechanismBaseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class CausalNode(_MechanismBaseModel):
    node_id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    role: Literal["intervention", "mediator", "outcome", "confounder"]


class CausalEdge(_MechanismBaseModel):
    source: str = Field(min_length=1)
    target: str = Field(min_length=1)
    sign: Literal["positive", "negative", "nonlinear"]
    description: str = Field(min_length=1)


class MechanisticProgram(_MechanismBaseModel):
    """Formal DAG specification of a proposed causal/mechanistic hypothesis."""

    program_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    claim_statement: str = Field(min_length=1)
    nodes: list[CausalNode] = Field(min_length=2)
    edges: list[CausalEdge] = Field(default_factory=list)
    invariants: list[str] = Field(default_factory=list)
    rival_mechanism_id: str | None = None
    literature_span_sha256s: list[str] = Field(default_factory=list)
    schema_version: str = MECHANISM_SCHEMA_VERSION

    @model_validator(mode="after")
    def _validate_dag_and_roles(self) -> "MechanisticProgram":
        node_ids: set[str] = set()
        interventions = 0
        outcomes = 0
        for node in self.nodes:
            if node.node_id in node_ids:
                raise ValueError(f"Duplicate causal node_id: {node.node_id!r}")
            node_ids.add(node.node_id)
            if node.role == "intervention":
                interventions += 1
            elif node.role == "outcome":
                outcomes += 1
        if interventions < 1:
            raise ValueError("MechanisticProgram requires at least one 'intervention' node")
        if outcomes < 1:
            raise ValueError("MechanisticProgram requires at least one 'outcome' node")

        adj: dict[str, list[str]] = {nid: [] for nid in node_ids}
        indegree: dict[str, int] = {nid: 0 for nid in node_ids}
        for edge in self.edges:
            if edge.source not in node_ids:
                raise ValueError(f"CausalEdge source {edge.source!r} is not in nodes")
            if edge.target not in node_ids:
                raise ValueError(f"CausalEdge target {edge.target!r} is not in nodes")
            if edge.source == edge.target:
                raise ValueError(f"Self-loop detected on node {edge.source!r}; graph must be a DAG")
            adj[edge.source].append(edge.target)
            indegree[edge.target] += 1

        # Kahn's topological sort to strictly reject any directed cycle
        queue = deque(sorted(nid for nid, deg in indegree.items() if deg == 0))
        visited = 0
        while queue:
            cur = queue.popleft()
            visited += 1
            for nxt in adj[cur]:
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    queue.append(nxt)
        if visited != len(node_ids):
            raise ValueError("Causal graph contains a directed cycle; MechanisticProgram must be a DAG")
        return self


__all__ = [
    "MECHANISM_SCHEMA_VERSION",
    "CausalEdge",
    "CausalNode",
    "MechanisticProgram",
]
