"""Deterministic 4-class discriminating intervention test battery compiler (M11)."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from ..core import digest
from .program import MECHANISM_SCHEMA_VERSION, MechanisticProgram, _MechanismBaseModel

MANDATORY_TEST_CLASSES = (
    "negative_control",
    "targeted_ablation",
    "invariance_perturbation",
    "formal_invariant_check",
)


class InterventionTestSpec(_MechanismBaseModel):
    """One compiled discriminating intervention or invariant check specification."""

    test_id: str = Field(min_length=1)
    kind: Literal[
        "negative_control",
        "targeted_ablation",
        "invariance_perturbation",
        "formal_invariant_check",
    ]
    target_nodes: list[str] = Field(default_factory=list)
    target_edges: list[str] = Field(default_factory=list)
    expected_behavior: str = Field(min_length=1)
    required: bool = True
    evaluator_kind: Literal["benchmark", "conservation", "external"]


class DiscriminatingTestBattery(_MechanismBaseModel):
    """Deterministic, content-addressed 4-class discriminating test battery."""

    battery_id: str = Field(min_length=1)
    program_id: str = Field(min_length=1)
    schema_version: str = MECHANISM_SCHEMA_VERSION
    tests: list[InterventionTestSpec] = Field(min_length=4)
    battery_sha256: str = Field(min_length=64, max_length=64)


class InterventionCompiler:
    """Compiles a `MechanisticProgram` DAG into a deterministic 4-class `DiscriminatingTestBattery`."""

    @staticmethod
    def _make_test_id(program_id: str, kind: str, key: Any) -> str:
        prefix = {
            "negative_control": "NEG",
            "targeted_ablation": "ABL",
            "invariance_perturbation": "INV",
            "formal_invariant_check": "FRM",
        }[kind]
        return f"IT-{prefix}-" + digest({"program_id": program_id, "kind": kind, "key": key})[:12]

    def compile(self, program: MechanisticProgram | dict[str, Any]) -> DiscriminatingTestBattery:
        prog = program if isinstance(program, MechanisticProgram) else MechanisticProgram.model_validate(program)
        interventions = sorted(n.node_id for n in prog.nodes if n.role == "intervention")
        mediators = sorted(n.node_id for n in prog.nodes if n.role == "mediator")
        outcomes = sorted(n.node_id for n in prog.nodes if n.role == "outcome")
        confounders = sorted(n.node_id for n in prog.nodes if n.role == "confounder")
        role_by_id = {n.node_id: n.role for n in prog.nodes}

        tests: list[InterventionTestSpec] = []

        # 1. Negative control (mandatory): null/permuted/severed intervention must show no spurious effect
        neg_nodes = interventions + outcomes
        tests.append(
            InterventionTestSpec(
                test_id=self._make_test_id(prog.program_id, "negative_control", neg_nodes),
                kind="negative_control",
                target_nodes=neg_nodes,
                target_edges=[],
                expected_behavior=(
                    f"Under null/permuted control on {interventions}, outcome {outcomes} must exhibit "
                    "no statistically significant gain (abstain; 0 false discoveries)."
                ),
                required=True,
                evaluator_kind="benchmark",
            )
        )

        # 2. Targeted ablation (mandatory): ablate core causal edges from intervention/mediator
        core_edges = sorted(
            (e for e in prog.edges if role_by_id.get(e.source) in {"intervention", "mediator"}),
            key=lambda e: (e.source, e.target, e.sign),
        )
        if core_edges:
            for edge in core_edges:
                edge_label = f"{edge.source}->{edge.target}"
                tests.append(
                    InterventionTestSpec(
                        test_id=self._make_test_id(prog.program_id, "targeted_ablation", edge_label),
                        kind="targeted_ablation",
                        target_nodes=[edge.source, edge.target],
                        target_edges=[edge_label],
                        expected_behavior=(
                            f"Ablating causal edge {edge_label} ({edge.sign}) must measurably degrade "
                            f"target outcome {outcomes} relative to the full mechanism."
                        ),
                        required=True,
                        evaluator_kind="benchmark",
                    )
                )
        else:
            fallback_edge = f"{interventions[0]}->{outcomes[0]}"
            tests.append(
                InterventionTestSpec(
                    test_id=self._make_test_id(prog.program_id, "targeted_ablation", fallback_edge),
                    kind="targeted_ablation",
                    target_nodes=interventions + outcomes,
                    target_edges=[fallback_edge],
                    expected_behavior=(
                        f"Ablating primary intervention {interventions[0]} must degrade outcome {outcomes[0]}."
                    ),
                    required=True,
                    evaluator_kind="benchmark",
                )
            )

        # 3. Invariance perturbation (mandatory): outcome / mechanism must remain invariant to confounders/nuisance shifts
        inv_targets = confounders if confounders else sorted(set(interventions + mediators))
        tests.append(
            InterventionTestSpec(
                test_id=self._make_test_id(prog.program_id, "invariance_perturbation", inv_targets),
                kind="invariance_perturbation",
                target_nodes=inv_targets,
                target_edges=[],
                expected_behavior=(
                    (
                        f"Perturbing confounder(s) {confounders} must leave causal effect on {outcomes} invariant."
                        if confounders
                        else f"Non-causal nuisance perturbations outside {inv_targets} must leave outcome {outcomes} invariant."
                    )
                ),
                required=True,
                evaluator_kind="benchmark",
            )
        )

        # 4. Formal / conservation invariant check (mandatory)
        invariants = [inv.strip() for inv in prog.invariants if isinstance(inv, str) and inv.strip()]
        if not invariants:
            invariants = ["All outputs remain finite (no NaN/Inf) and respect physical/conservation bounds."]
        for inv in sorted(set(invariants)):
            tests.append(
                InterventionTestSpec(
                    test_id=self._make_test_id(prog.program_id, "formal_invariant_check", inv),
                    kind="formal_invariant_check",
                    target_nodes=outcomes,
                    target_edges=[],
                    expected_behavior=f"Verify invariant holds strictly: {inv}",
                    required=True,
                    evaluator_kind="conservation",
                )
            )

        battery_payload = {
            "program_id": prog.program_id,
            "schema_version": MECHANISM_SCHEMA_VERSION,
            "tests": [t.to_dict() for t in tests],
        }
        battery_sha = digest(battery_payload)
        return DiscriminatingTestBattery(
            battery_id="BAT-" + battery_sha[:16],
            program_id=prog.program_id,
            schema_version=MECHANISM_SCHEMA_VERSION,
            tests=tests,
            battery_sha256=battery_sha,
        )


__all__ = [
    "MANDATORY_TEST_CLASSES",
    "DiscriminatingTestBattery",
    "InterventionCompiler",
    "InterventionTestSpec",
]
