"""Deterministic single-scientific-authority adjudication gate for M10 research swarm."""
from __future__ import annotations

from typing import Sequence

from .protocol import (
    AdjudicationDecision,
    EngineerEnvelope,
    ScoutEnvelope,
    SkepticEnvelope,
    StatisticianEnvelope,
    TheoristEnvelope,
    make_decision_id,
)


class AdjudicationGate:
    """Fail-closed deterministic gate adjudicating all 5 untrusted swarm roles.

    Hard invariants:
    - Always emits `authority_boundary="single_scientific_authority"` and `confirmation_unlocked=False`.
    - Any blocking Skeptic verdict/severity or Engineer protected-path violation -> `blocked_by_skeptic`.
    - Any Statistician budget/null-control rejection -> `rejected_budget`.
    - Any missing grounding, missing falsifiability/baselines/null-control, failed pre-flight,
      or Skeptic challenge -> `needs_revision`.
    - Emits `approved_for_dev` ONLY when every single role gate passes cleanly.
    """

    def adjudicate(
        self,
        scout: ScoutEnvelope,
        theorist: TheoristEnvelope,
        engineer: EngineerEnvelope,
        skeptic_envelopes: Sequence[SkepticEnvelope],
        statistician: StatisticianEnvelope,
    ) -> AdjudicationDecision:
        round_idx = theorist.round_idx
        proposal_id = theorist.hypothesis_id
        skeptics = list(skeptic_envelopes)

        # 1. Skeptic / policy hard block (highest priority, fail-closed)
        blocking_ids: list[str] = []
        block_reasons: list[str] = []
        for sk in skeptics:
            if sk.verdict == "block" or sk.severity == "blocking":
                blocking_ids.append(sk.envelope_id)
                detail = "; ".join(sk.findings) if sk.findings else sk.check_kind
                block_reasons.append(f"Skeptic {sk.envelope_id} blocked ({sk.check_kind}): {detail}")
        if engineer.protected_path_violations:
            block_reasons.append(
                "Engineer attempted to modify protected path(s): "
                + ", ".join(sorted(engineer.protected_path_violations))
            )
        if block_reasons:
            return AdjudicationDecision(
                decision_id=make_decision_id(proposal_id, round_idx, "blocked_by_skeptic"),
                proposal_id=proposal_id,
                round_idx=round_idx,
                outcome="blocked_by_skeptic",
                reasons=block_reasons,
                blocking_skeptic_ids=blocking_ids,
                statistician_envelope_id=statistician.envelope_id,
            )

        # 2. Statistician budget / multiplicity / null-control gate
        budget_reasons: list[str] = []
        if not statistician.approved:
            budget_reasons.append(f"Statistician rejected proposal: {statistician.reason}")
        if statistician.dev_runs_planned <= 0:
            budget_reasons.append("Statistician dev_runs_planned must be >= 1")
        if statistician.dev_runs_planned > statistician.dev_runs_remaining:
            budget_reasons.append(
                f"Planned dev runs ({statistician.dev_runs_planned}) exceed remaining budget ({statistician.dev_runs_remaining})"
            )
        if not statistician.null_control_verified:
            budget_reasons.append("Statistician could not verify null_control_plan")
        if budget_reasons:
            return AdjudicationDecision(
                decision_id=make_decision_id(proposal_id, round_idx, "rejected_budget"),
                proposal_id=proposal_id,
                round_idx=round_idx,
                outcome="rejected_budget",
                reasons=budget_reasons,
                blocking_skeptic_ids=[],
                statistician_envelope_id=statistician.envelope_id,
            )

        # 3. Grounding, falsifiability, pre-flight, and Skeptic challenge gate
        revision_reasons: list[str] = []
        if not scout.claim_ids or not scout.span_sha256s:
            revision_reasons.append("Scout envelope lacks grounded claim_ids or span_sha256s")
        if not theorist.predictions:
            revision_reasons.append("Theorist envelope lacks falsifiable predictions")
        if not theorist.discriminating_baselines:
            revision_reasons.append("Theorist envelope lacks discriminating_baselines")
        if not theorist.null_control_plan or not theorist.null_control_plan.strip():
            revision_reasons.append("Theorist envelope lacks null_control_plan")
        if not theorist.falsification_criteria or not theorist.falsification_criteria.strip():
            revision_reasons.append("Theorist envelope lacks falsification_criteria")
        if not engineer.preflight_ok:
            revision_reasons.append("Engineer pre-flight check did not pass")
        if not skeptics:
            revision_reasons.append("Missing Skeptic audit envelope (fail-closed)")
        for sk in skeptics:
            if sk.verdict == "challenge":
                detail = "; ".join(sk.required_remediation or sk.findings) or sk.check_kind
                revision_reasons.append(f"Skeptic {sk.envelope_id} challenged ({sk.check_kind}): {detail}")

        if revision_reasons:
            return AdjudicationDecision(
                decision_id=make_decision_id(proposal_id, round_idx, "needs_revision"),
                proposal_id=proposal_id,
                round_idx=round_idx,
                outcome="needs_revision",
                reasons=revision_reasons,
                blocking_skeptic_ids=[],
                statistician_envelope_id=statistician.envelope_id,
            )

        # 4. All 5 role gates passed -> approved_for_dev (confirmation stays locked!)
        return AdjudicationDecision(
            decision_id=make_decision_id(proposal_id, round_idx, "approved_for_dev"),
            proposal_id=proposal_id,
            round_idx=round_idx,
            outcome="approved_for_dev",
            reasons=[
                f"All 5 role gates passed (tau_eff={statistician.tau_eff:.4f}, M={statistician.multiplicity_m_after}); "
                "approved for isolated dev execution only (confirmation remains locked)."
            ],
            blocking_skeptic_ids=[],
            statistician_envelope_id=statistician.envelope_id,
        )


__all__ = ["AdjudicationGate"]
