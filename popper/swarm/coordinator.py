"""M10-2: Multi-round 5-role research swarm debate coordinator under Single Scientific Authority."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from ..core import ProtocolError
from ..literature import LiteratureGraphStore
from ..research.repo_evolution import MultiFileRepoEvolutionEngine, RepoPatchSet
from .adjudicator import AdjudicationGate
from .protocol import (
    AdjudicationDecision,
    EngineerEnvelope,
    ScoutEnvelope,
    SkepticEnvelope,
    StatisticianEnvelope,
    TheoristEnvelope,
)
from .queue_store import SwarmDebateStore
from .roles import (
    EngineerAgent,
    ScoutAgent,
    SkepticAgent,
    StatisticianAgent,
    TheoristAgent,
)


@dataclass(frozen=True)
class SwarmRoundRecord:
    """Complete immutable audit snapshot of a single debate round."""

    round_idx: int
    scout: ScoutEnvelope
    theorist: TheoristEnvelope
    engineer: EngineerEnvelope
    skeptics: tuple[SkepticEnvelope, ...]
    statistician: StatisticianEnvelope
    decision: AdjudicationDecision

    def to_dict(self) -> dict[str, Any]:
        return {
            "round_idx": self.round_idx,
            "scout": self.scout.to_dict(),
            "theorist": self.theorist.to_dict(),
            "engineer": self.engineer.to_dict(),
            "skeptics": [s.to_dict() for s in self.skeptics],
            "statistician": self.statistician.to_dict(),
            "decision": self.decision.to_dict(),
        }


@dataclass(frozen=True)
class SwarmRunResult:
    """Final result of a bounded multi-round research swarm run."""

    outcome: str
    rounds_completed: int
    final_decision: AdjudicationDecision
    rounds: tuple[SwarmRoundRecord, ...]
    chain_verification: dict[str, Any]
    worktree_path: str | None = None
    tree_sha256: str | None = None
    evaluation_receipt: dict[str, Any] | None = None
    authority_boundary: str = "single_scientific_authority"
    confirmation_unlocked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "rounds_completed": self.rounds_completed,
            "final_decision": self.final_decision.to_dict(),
            "rounds": [r.to_dict() for r in self.rounds],
            "chain_verification": dict(self.chain_verification),
            "worktree_path": self.worktree_path,
            "tree_sha256": self.tree_sha256,
            "evaluation_receipt": self.evaluation_receipt,
            "authority_boundary": self.authority_boundary,
            "confirmation_unlocked": False,
        }


class ResearchSwarmCoordinator:
    """Orchestrates bounded multi-round 5-role debate + optional dev-only M9 execution."""

    def __init__(
        self,
        debate_store: SwarmDebateStore,
        *,
        literature_store: LiteratureGraphStore | None = None,
        repo_engine: MultiFileRepoEvolutionEngine | None = None,
        evaluator: Any | None = None,
        patch_set: RepoPatchSet | dict[str, Any] | None = None,
        patch_provider: Callable[[TheoristEnvelope, int, list[str]], RepoPatchSet | dict[str, Any] | None] | None = None,
        scout: ScoutAgent | None = None,
        theorist: TheoristAgent | None = None,
        engineer: EngineerAgent | None = None,
        skeptic: SkepticAgent | None = None,
        statistician: StatisticianAgent | None = None,
        max_rounds: int = 3,
        dev_budget: int = 4,
        current_m: int = 0,
        evaluator_id: str = "mae-v1",
        threshold: float = 0.05,
        scope: str = "registered_dev_scope",
        smoke_command: tuple[str, ...] | list[str] | None = None,
        keep_worktree: bool = False,
    ) -> None:
        if type(max_rounds) is not int or max_rounds < 1:
            raise ProtocolError("max_rounds must be a positive integer")
        if type(dev_budget) is not int or dev_budget < 0:
            raise ProtocolError("dev_budget must be a non-negative integer")
        self.debate_store = debate_store
        self.literature_store = literature_store
        self.repo_engine = repo_engine
        self.evaluator = evaluator
        self.max_rounds = max_rounds
        self.dev_budget = dev_budget
        self.current_m = max(0, int(current_m))
        self.keep_worktree = bool(keep_worktree)
        self.smoke_command = tuple(smoke_command) if smoke_command is not None else None

        self.scout = scout or ScoutAgent(literature_store)
        self.theorist = theorist or TheoristAgent(
            literature_store,
            evaluator_id=evaluator_id,
            threshold=threshold,
            scope=scope,
        )
        self.engineer = engineer or EngineerAgent(
            repo_engine,
            patch_set=patch_set,
            patch_provider=patch_provider,
            smoke_command=self.smoke_command,
        )
        self.skeptic = skeptic or SkepticAgent()
        self.statistician = statistician or StatisticianAgent()
        self.gate = AdjudicationGate()

    def run(self, *, topic: str | None = None) -> SwarmRunResult:
        rounds: list[SwarmRoundRecord] = []
        remediation: list[str] = []
        final_decision: AdjudicationDecision | None = None
        approved_engineer: EngineerEnvelope | None = None

        for round_idx in range(1, self.max_rounds + 1):
            scout_env = self.scout.run(
                round_idx=round_idx, topic=topic, remediation=remediation
            )
            self.debate_store.append_envelope(scout_env)

            theorist_env = self.theorist.run(
                scout_env, round_idx=round_idx, remediation=remediation
            )
            self.debate_store.append_envelope(theorist_env)

            engineer_env = self.engineer.run(
                theorist_env, round_idx=round_idx, remediation=remediation
            )
            self.debate_store.append_envelope(engineer_env)

            skeptic_envs = self.skeptic.run(
                scout_env, theorist_env, engineer_env, round_idx=round_idx
            )
            for s_env in skeptic_envs:
                self.debate_store.append_envelope(s_env)

            stat_env = self.statistician.run(
                theorist_env,
                round_idx=round_idx,
                dev_runs_remaining=self.dev_budget,
                current_m=self.current_m,
            )
            self.debate_store.append_envelope(stat_env)

            decision = self.gate.adjudicate(
                scout_env, theorist_env, engineer_env, skeptic_envs, stat_env
            )
            self.debate_store.append_decision(decision)

            rounds.append(
                SwarmRoundRecord(
                    round_idx=round_idx,
                    scout=scout_env,
                    theorist=theorist_env,
                    engineer=engineer_env,
                    skeptics=tuple(skeptic_envs),
                    statistician=stat_env,
                    decision=decision,
                )
            )
            final_decision = decision

            if decision.outcome == "approved_for_dev":
                approved_engineer = engineer_env
                break
            if decision.outcome == "rejected_budget":
                break

            # Collect actionable remediation for the next round
            next_rem: list[str] = []
            for s_env in skeptic_envs:
                for item in s_env.required_remediation:
                    if item not in next_rem:
                        next_rem.append(item)
            for reason in decision.reasons:
                if reason not in next_rem:
                    next_rem.append(reason)
            remediation = next_rem

        assert final_decision is not None

        worktree_path: str | None = None
        tree_sha256: str | None = None
        evaluation_receipt: dict[str, Any] | None = None

        if (
            final_decision.outcome == "approved_for_dev"
            and self.repo_engine is not None
            and approved_engineer is not None
            and approved_engineer.patch_set_dict
        ):
            patch_obj = RepoPatchSet.from_dict(approved_engineer.patch_set_dict)
            apply_res = self.repo_engine.apply(
                patch_obj,
                smoke_command=self.smoke_command,
                cleanup_on_failure=True,
            )
            try:
                if apply_res.ok and apply_res.worktree_path:
                    worktree_path = apply_res.worktree_path
                    tree_sha256 = apply_res.tree_sha256
                    if self.evaluator is not None:
                        receipt = self.evaluator.evaluate(
                            apply_res.worktree_path,
                            candidate_tree_sha256=apply_res.tree_sha256,
                        )
                        evaluation_receipt = (
                            receipt.to_dict()
                            if hasattr(receipt, "to_dict")
                            else dict(receipt)
                        )
            finally:
                if apply_res.worktree_path and not self.keep_worktree:
                    self.repo_engine.cleanup_worktree(apply_res.worktree_path)
                    worktree_path = None

        chain_check = self.debate_store.verify_chain()
        return SwarmRunResult(
            outcome=final_decision.outcome,
            rounds_completed=len(rounds),
            final_decision=final_decision,
            rounds=tuple(rounds),
            chain_verification=chain_check,
            worktree_path=worktree_path,
            tree_sha256=tree_sha256,
            evaluation_receipt=evaluation_receipt,
            authority_boundary="single_scientific_authority",
            confirmation_unlocked=False,
        )


__all__ = [
    "ResearchSwarmCoordinator",
    "SwarmRoundRecord",
    "SwarmRunResult",
]
