"""Unit & adversarial tests for M10-1 5-role swarm protocol, hash-chained queue, and adjudication gate."""
from __future__ import annotations

import sqlite3

from pydantic import ValidationError
import pytest

from popper.core import ProtocolError
from popper.swarm import (
    AdjudicationDecision,
    AdjudicationGate,
    EngineerEnvelope,
    ScoutEnvelope,
    SkepticEnvelope,
    StatisticianEnvelope,
    SwarmDebateStore,
    TheoristEnvelope,
    make_envelope_id,
)


def _valid_envelopes(round_idx: int = 1):
    scout = ScoutEnvelope(
        envelope_id=make_envelope_id("scout", round_idx, {"topic": "noise"}),
        round_idx=round_idx,
        topic="heavy-tailed noise",
        gap_ids=["GAP-001"],
        claim_ids=["CLM-A", "CLM-B"],
        contradiction_ids=["CTR-1"],
        ft_ids=["FT-A", "FT-B"],
        span_sha256s=["a" * 64, "b" * 64],
        summary="Empirical conflict between Paper A and Paper B under heavy-tailed noise.",
    )
    theorist = TheoristEnvelope(
        envelope_id=make_envelope_id("theorist", round_idx, {"h": "H1"}),
        round_idx=round_idx,
        scout_envelope_id=scout.envelope_id,
        hypothesis_id="H-swarm-1",
        statement="Huber-regularized quadratic model reduces MAE under heavy-tailed noise.",
        mechanism_sketch="Quadratic features capture curvature while Huber loss bounds outlier gradients.",
        falsification_criteria="Refuted if dev MAE improvement <= 0.05 relative to linear baseline.",
        predictions=[{"metric": "mae", "direction": "min", "threshold": 0.05, "scope": "dev"}],
        discriminating_baselines=["linear_baseline", "unregularized_quadratic"],
        null_control_plan="Evaluate on pure-noise null synthetic fixture; expect abstention (0 false discoveries).",
        charter_id="CHARTER-001",
    )
    engineer = EngineerEnvelope(
        envelope_id=make_envelope_id("engineer", round_idx, {"p": "P1"}),
        round_idx=round_idx,
        theorist_envelope_id=theorist.envelope_id,
        patch_set_dict={"ops": [{"op": "search_replace", "path": "src/solver.py", "edits": [{"old_text": "a", "new_text": "b"}]}]},
        target_files=["src/solver.py"],
        preflight_ok=True,
        protected_path_violations=[],
        notes="Pre-flight syntax and smoke checks passed.",
    )
    skeptic = SkepticEnvelope(
        envelope_id=make_envelope_id("skeptic", round_idx, {"v": "approve"}),
        round_idx=round_idx,
        target_envelope_id=engineer.envelope_id,
        verdict="approve",
        severity="info",
        check_kind="clear",
        findings=[],
        required_remediation=[],
    )
    statistician = StatisticianEnvelope(
        envelope_id=make_envelope_id("statistician", round_idx, {"m": 2}),
        round_idx=round_idx,
        target_envelope_id=theorist.envelope_id,
        approved=True,
        dev_runs_planned=1,
        dev_runs_remaining=4,
        multiplicity_m_after=2,
        tau_eff=0.062,
        null_control_verified=True,
        reason="Within dev budget; null control verified.",
    )
    return scout, theorist, engineer, skeptic, statistician


def test_authority_lock_and_extra_forbid_on_protocol_models():
    scout, theorist, _eng, _sk, stat = _valid_envelopes()
    assert scout.role == "scout"
    assert theorist.role == "theorist"

    # Attempt to unlock confirmation or change authority_boundary is strictly rejected
    with pytest.raises(ValidationError):
        AdjudicationDecision(
            decision_id="ADJ-EVIL-1",
            proposal_id="H-1",
            round_idx=1,
            outcome="approved_for_dev",
            confirmation_unlocked=True,  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError):
        AdjudicationDecision(
            decision_id="ADJ-EVIL-2",
            proposal_id="H-1",
            round_idx=1,
            outcome="approved_for_dev",
            authority_boundary="swarm_override",  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError):
        ScoutEnvelope(
            envelope_id="ENV-1",
            round_idx=1,
            summary="Extra field test",
            secret_override=True,  # type: ignore[call-arg]
        )
    assert stat.to_dict()["approved"] is True


def test_adjudication_gate_happy_path_and_all_fail_closed_branches():
    gate = AdjudicationGate()
    scout, theorist, engineer, skeptic, statistician = _valid_envelopes()

    # 1. Happy path -> approved_for_dev with confirmation locked
    dec_ok = gate.adjudicate(scout, theorist, engineer, [skeptic], statistician)
    assert dec_ok.outcome == "approved_for_dev"
    assert dec_ok.confirmation_unlocked is False
    assert dec_ok.authority_boundary == "single_scientific_authority"
    assert dec_ok.blocking_skeptic_ids == []

    # 2. Skeptic block -> blocked_by_skeptic
    sk_block = skeptic.model_copy(
        update={
            "envelope_id": "ENV-SKEP-BLK",
            "verdict": "block",
            "severity": "blocking",
            "check_kind": "leakage_probe",
            "findings": ["Detected holdout reference in prompt"],
            "required_remediation": ["Remove holdout reference"],
        }
    )
    dec_blk = gate.adjudicate(scout, theorist, engineer, [skeptic, sk_block], statistician)
    assert dec_blk.outcome == "blocked_by_skeptic"
    assert dec_blk.blocking_skeptic_ids == ["ENV-SKEP-BLK"]
    assert dec_blk.confirmation_unlocked is False

    # 3. Engineer protected_path_violations -> blocked_by_skeptic even if Skeptic approved
    eng_viol = engineer.model_copy(update={"protected_path_violations": ["eval/benchmark.py"]})
    dec_viol = gate.adjudicate(scout, theorist, eng_viol, [skeptic], statistician)
    assert dec_viol.outcome == "blocked_by_skeptic"
    assert any("eval/benchmark.py" in r for r in dec_viol.reasons)

    # 4. Statistician budget exceeded / not approved / null control unverified -> rejected_budget
    stat_over = statistician.model_copy(update={"dev_runs_planned": 5, "dev_runs_remaining": 2})
    assert gate.adjudicate(scout, theorist, engineer, [skeptic], stat_over).outcome == "rejected_budget"
    stat_no_null = statistician.model_copy(update={"null_control_verified": False})
    assert gate.adjudicate(scout, theorist, engineer, [skeptic], stat_no_null).outcome == "rejected_budget"
    stat_rej = statistician.model_copy(update={"approved": False, "reason": "Insufficient power"})
    assert gate.adjudicate(scout, theorist, engineer, [skeptic], stat_rej).outcome == "rejected_budget"

    # 5. Missing grounding / missing falsifiability / preflight fail / challenge / missing skeptic -> needs_revision
    scout_ungrounded = scout.model_copy(update={"span_sha256s": []})
    assert gate.adjudicate(scout_ungrounded, theorist, engineer, [skeptic], statistician).outcome == "needs_revision"
    theorist_no_pred = theorist.model_copy(update={"predictions": []})
    assert gate.adjudicate(scout, theorist_no_pred, engineer, [skeptic], statistician).outcome == "needs_revision"
    eng_fail = engineer.model_copy(update={"preflight_ok": False})
    assert gate.adjudicate(scout, theorist, eng_fail, [skeptic], statistician).outcome == "needs_revision"
    sk_challenge = skeptic.model_copy(
        update={
            "verdict": "challenge",
            "severity": "warning",
            "check_kind": "confounder",
            "required_remediation": ["Add seed sensitivity control"],
        }
    )
    assert gate.adjudicate(scout, theorist, engineer, [sk_challenge], statistician).outcome == "needs_revision"
    assert gate.adjudicate(scout, theorist, engineer, [], statistician).outcome == "needs_revision"


def test_swarm_debate_store_hash_chain_tamper_detection_and_readonly(tmp_path):
    db_path = tmp_path / "debate.sqlite"
    gate = AdjudicationGate()
    scout, theorist, engineer, skeptic, statistician = _valid_envelopes()
    decision = gate.adjudicate(scout, theorist, engineer, [skeptic], statistician)

    with SwarmDebateStore(db_path) as store:
        for env in (scout, theorist, engineer, skeptic, statistician):
            store.append_envelope(env)
        store.append_decision(decision)

        chain = store.verify_chain()
        assert chain == {"ok": True, "count": 6, "reason": None}
        assert len(store.list_envelopes()) == 5
        assert len(store.list_envelopes(role="skeptic")) == 1
        assert len(store.list_decisions()) == 1

        summary = store.summary()
        assert summary["chain_ok"] is True
        assert summary["total_entries"] == 6
        assert summary["confirmation_unlocked"] is False
        assert summary["latest_decision"]["outcome"] == "approved_for_dev"

    # Read-only mode queries succeed and writes are blocked
    with SwarmDebateStore(db_path, readonly=True) as ro:
        assert ro.verify_chain()["ok"] is True
        with pytest.raises(ProtocolError, match="Read-only"):
            ro.append_decision(decision)

    # Tamper payload directly in SQLite -> verify_chain() catches it immediately
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE debate_entries SET payload_json = replace(payload_json, 'approved_for_dev', 'tampered') "
            "WHERE entry_kind = 'decision'"
        )
        conn.commit()
    finally:
        conn.close()

    with SwarmDebateStore(db_path, readonly=True) as ro_tampered:
        res = ro_tampered.verify_chain()
        assert res["ok"] is False
        assert "Hash mismatch" in (res["reason"] or "")
