"""Unit & adversarial tests for M11 Mechanistic & Causal Intervention Compiler."""
from __future__ import annotations

from pydantic import ValidationError
import pytest

from popper.core import ProtocolError
from popper.mechanism import (
    MANDATORY_TEST_CLASSES,
    CausalEdge,
    CausalNode,
    InterventionCompiler,
    InterventionTestResult,
    MechanismAdjudicator,
    MechanisticProgram,
)


def _sample_program() -> MechanisticProgram:
    return MechanisticProgram(
        program_id="PROG-VERLET-01",
        title="Symplectic Velocity Verlet Energy Conservation Mechanism",
        claim_statement="Replacing explicit Euler with Velocity Verlet preserves phase-space area and bounds energy drift.",
        nodes=[
            CausalNode(node_id="symplectic_step", label="Velocity Verlet Integrator", role="intervention"),
            CausalNode(node_id="phase_area", label="Phase-Space Area Preservation", role="mediator"),
            CausalNode(node_id="energy_drift", label="Long-Horizon Energy Drift", role="outcome"),
            CausalNode(node_id="step_seed", label="Initial Phase Angle", role="confounder"),
        ],
        edges=[
            CausalEdge(
                source="symplectic_step",
                target="phase_area",
                sign="positive",
                description="Symplectic leapfrog preserves Jacobian determinant = 1.",
            ),
            CausalEdge(
                source="phase_area",
                target="energy_drift",
                sign="negative",
                description="Area preservation prevents secular energy growth.",
            ),
            CausalEdge(
                source="step_seed",
                target="energy_drift",
                sign="nonlinear",
                description="Initial phase confounder should not induce secular drift.",
            ),
        ],
        invariants=["|E(t) - E(0)| <= 1e-3 across 1000 oscillation steps"],
        rival_mechanism_id="PROG-SMALL-DT-EULER",
        literature_span_sha256s=["a" * 64],
    )


def test_mechanistic_program_dag_and_role_validation():
    prog = _sample_program()
    assert prog.program_id == "PROG-VERLET-01"
    assert len(prog.nodes) == 4

    # 1. Directed 3-node cycle rejected
    with pytest.raises(ValidationError, match="cycle"):
        MechanisticProgram(
            program_id="PROG-CYCLE",
            title="Cyclic",
            claim_statement="Cycle test",
            nodes=[
                CausalNode(node_id="a", label="A", role="intervention"),
                CausalNode(node_id="b", label="B", role="mediator"),
                CausalNode(node_id="c", label="C", role="outcome"),
            ],
            edges=[
                CausalEdge(source="a", target="b", sign="positive", description="a->b"),
                CausalEdge(source="b", target="c", sign="positive", description="b->c"),
                CausalEdge(source="c", target="a", sign="negative", description="c->a cycle"),
            ],
        )

    # 2. Self-loop rejected
    with pytest.raises(ValidationError, match="Self-loop"):
        MechanisticProgram(
            program_id="PROG-SELF",
            title="Self",
            claim_statement="Self-loop test",
            nodes=[
                CausalNode(node_id="a", label="A", role="intervention"),
                CausalNode(node_id="b", label="B", role="outcome"),
            ],
            edges=[CausalEdge(source="a", target="a", sign="positive", description="loop")],
        )

    # 3. Missing intervention or missing outcome rejected
    with pytest.raises(ValidationError, match="intervention"):
        MechanisticProgram(
            program_id="PROG-NO-INT",
            title="No int",
            claim_statement="No intervention",
            nodes=[
                CausalNode(node_id="a", label="A", role="mediator"),
                CausalNode(node_id="b", label="B", role="outcome"),
            ],
        )
    with pytest.raises(ValidationError, match="outcome"):
        MechanisticProgram(
            program_id="PROG-NO-OUT",
            title="No out",
            claim_statement="No outcome",
            nodes=[
                CausalNode(node_id="a", label="A", role="intervention"),
                CausalNode(node_id="b", label="B", role="mediator"),
            ],
        )

    # 4. Unknown edge endpoint rejected
    with pytest.raises(ValidationError, match="not in nodes"):
        MechanisticProgram(
            program_id="PROG-BAD-EDGE",
            title="Bad edge",
            claim_statement="Unknown endpoint",
            nodes=[
                CausalNode(node_id="a", label="A", role="intervention"),
                CausalNode(node_id="b", label="B", role="outcome"),
            ],
            edges=[CausalEdge(source="a", target="ghost", sign="positive", description="bad")],
        )


def test_intervention_compiler_4_classes_and_deterministic_hash():
    prog = _sample_program()
    compiler = InterventionCompiler()
    bat1 = compiler.compile(prog)
    bat2 = compiler.compile(prog.to_dict())

    assert bat1 == bat2
    assert bat1.battery_id.startswith("BAT-")
    assert len(bat1.battery_sha256) == 64

    kinds = {t.kind for t in bat1.tests}
    assert set(MANDATORY_TEST_CLASSES) == kinds
    assert all(t.required for t in bat1.tests)
    # 1 neg_ctrl + 2 core edges (symplectic_step->phase_area, phase_area->energy_drift) + 1 inv_pert + 1 formal = 5
    assert len(bat1.tests) == 5
    inv_test = next(t for t in bat1.tests if t.kind == "invariance_perturbation")
    assert inv_test.target_nodes == ["step_seed"]
    frm_test = next(t for t in bat1.tests if t.kind == "formal_invariant_check")
    assert frm_test.evaluator_kind == "conservation"


def test_mechanism_adjudicator_all_four_verdict_branches_and_tamper_checks():
    compiler = InterventionCompiler()
    adjudicator = MechanismAdjudicator()
    battery = compiler.compile(_sample_program())

    all_pass = [
        InterventionTestResult(
            test_id=t.test_id,
            kind=t.kind,
            passed=True,
            metric_delta=0.15 if t.kind != "negative_control" else 0.001,
            evaluator_receipt_sha256="b" * 64,
        )
        for t in battery.tests
    ]

    # 1. Corroborated (ONLY when 100% of required tests across all 4 classes pass)
    v_ok = adjudicator.adjudicate(battery, all_pass)
    assert v_ok.mechanism_status == "mechanistically_corroborated_within_tested_interventions"
    assert len(v_ok.passed_tests) == len(battery.tests)
    assert v_ok.failed_tests == []
    assert v_ok.missing_tests == []
    assert v_ok.verdict_id.startswith("MVR-")

    # 2. Negative control failure -> confounded (even if all other tests passed)
    neg_fail = [
        r.model_copy(update={"passed": False}) if r.kind == "negative_control" else r
        for r in all_pass
    ]
    v_conf = adjudicator.adjudicate(battery, neg_fail)
    assert v_conf.mechanism_status == "confounded"
    assert len(v_conf.failed_tests) == 1

    # 3. Targeted ablation failure -> refuted
    abl_fail = [
        r.model_copy(update={"passed": False}) if r.kind == "targeted_ablation" else r
        for r in all_pass
    ]
    v_ref = adjudicator.adjudicate(battery, abl_fail)
    assert v_ref.mechanism_status == "refuted"
    assert len(v_ref.failed_tests) >= 1

    # 4. Formal invariant failure -> refuted
    frm_fail = [
        r.model_copy(update={"passed": False}) if r.kind == "formal_invariant_check" else r
        for r in all_pass
    ]
    assert adjudicator.adjudicate(battery, frm_fail).mechanism_status == "refuted"

    # 5. Missing required test -> inconclusive
    v_inc = adjudicator.adjudicate(battery, all_pass[:-1])
    assert v_inc.mechanism_status == "inconclusive"
    assert len(v_inc.missing_tests) == 1

    # 6. Tampered battery_sha256 rejected
    tampered = battery.model_copy(update={"battery_sha256": "0" * 64})
    with pytest.raises(ProtocolError, match="battery_sha256"):
        adjudicator.adjudicate(tampered, all_pass)

    # 7. Unknown test_id or duplicate test_id rejected
    with pytest.raises(ProtocolError, match="unknown test_id"):
        adjudicator.adjudicate(
            battery,
            [InterventionTestResult(test_id="IT-GHOST", kind="negative_control", passed=True)],
        )
    with pytest.raises(ProtocolError, match="Duplicate"):
        adjudicator.adjudicate(battery, [all_pass[0], all_pass[0]])
