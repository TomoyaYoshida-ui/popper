"""M10-2 tests: 5-role autonomous agents and multi-round ResearchSwarmCoordinator."""
from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
import sys

import pytest

from popper.literature import LiteratureGraphStore, ingest_corpus_bundle
from popper.research.domain_evaluators import BenchmarkSuiteEvaluator
from popper.research.repo_evolution import (
    MultiFileRepoEvolutionEngine,
    RepoEvolutionPolicy,
    RepoPatchOp,
    RepoPatchSet,
)
from popper.swarm import SwarmDebateStore
from popper.swarm.coordinator import ResearchSwarmCoordinator
from popper.swarm.roles import (
    EngineerAgent,
    ScoutAgent,
    SkepticAgent,
    StatisticianAgent,
    TheoristAgent,
)


def _init_literature_store(tmp_path: Path) -> LiteratureGraphStore:
    ft_a = "Results: Adding interaction f0 * f1 reduces MAE by 20% over additive ridge."
    ft_b = "Findings: Interaction f0 * f1 fails to improve MAE when lambda > 1.0."
    bundle = {
        "papers": [
            {"paper_id": "P-a", "title": "Paper A", "year": 2025, "access_tier": "fulltext", "fulltext": ft_a},
            {"paper_id": "P-b", "title": "Paper B", "year": 2025, "access_tier": "fulltext", "fulltext": ft_b},
        ],
        "claims": [
            {"claim_id": "CLM-a", "paper_id": "P-a", "claim_type": "finding", "statement": "f0 * f1 reduces MAE by 20%", "quote": ft_a},
            {"claim_id": "CLM-b", "paper_id": "P-b", "claim_type": "finding", "statement": "f0 * f1 fails when lambda > 1.0", "quote": ft_b},
        ],
        "citations": [],
        "contradictions": [
            {
                "claim_a_id": "CLM-a",
                "claim_b_id": "CLM-b",
                "contradiction_type": "empirical_conflict",
                "summary": "Conflicting MAE gains for f0 * f1 under regularization shift.",
            }
        ],
    }
    store = LiteratureGraphStore(tmp_path / "lit.sqlite")
    ingest_corpus_bundle(store, bundle)
    return store


def _init_git_repo(repo_dir: Path) -> tuple[Path, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "src").mkdir()
    (repo_dir / "eval").mkdir()
    (repo_dir / "src" / "solver.py").write_text(
        "def predict(x):\n    return 1.0 * x\n",
        encoding="utf-8",
    )
    eval_script = repo_dir / "eval" / "benchmark.py"
    eval_script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path.cwd()))\n"
        "from src.solver import predict\n"
        "err = sum(abs(predict(x) - (1.0 * x + 2.0 * x * x)) for x in [1.0, 2.0, 3.0]) / 3.0\n"
        "print(json.dumps({'metrics': {'mae': round(err, 6)}, 'passed': err < 0.1}))\n",
        encoding="utf-8",
    )
    eval_sha = hashlib.sha256(eval_script.read_bytes()).hexdigest()

    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@popper.local"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Popper Test"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    return eval_script, eval_sha


def test_multi_round_skeptic_block_then_remediation_then_approval(tmp_path: Path):
    lit = _init_literature_store(tmp_path)
    debate = SwarmDebateStore(tmp_path / "debate.sqlite")
    try:
        # Round 1: Theorist omits null_control_plan & overclaims "proves mechanism" -> Skeptic blocks.
        # Round 2: Theorist reads remediation and fixes both -> approved_for_dev!
        def adaptive_theorist(ctx: dict) -> dict:
            r = ctx["round_idx"]
            if r == 1:
                return {
                    "hypothesis_id": "H-r1",
                    "statement": "This intervention proves mechanism with 100% certain gains.",
                    "mechanism_sketch": "Direct interaction feature.",
                    "falsification_criteria": "MAE does not drop.",
                    "predictions": ["MAE drops by 0.05"],
                    "discriminating_baselines": ["Additive ridge"],
                    "null_control_plan": "",
                }
            assert any("null_control_plan" in rem for rem in ctx["remediation"])
            return {
                "hypothesis_id": "H-r2",
                "statement": "Adaptive interaction reduces dev MAE by >= 0.05 over additive ridge.",
                "mechanism_sketch": "Tests f0 * f1 with tuned regularization on dev split.",
                "falsification_criteria": "Dev MAE improvement < 0.05 or fails null control.",
                "predictions": ["Dev MAE improves >= 0.05 over additive ridge."],
                "discriminating_baselines": ["Frozen control baseline", "Additive ridge"],
                "null_control_plan": "Pure-noise negative control requiring null FDR <= 0.05.",
            }

        coord = ResearchSwarmCoordinator(
            debate,
            literature_store=lit,
            theorist=TheoristAgent(lit, proposer_fn=adaptive_theorist),
            max_rounds=3,
            dev_budget=4,
        )
        res = coord.run(topic="MAE")
        assert res.outcome == "approved_for_dev"
        assert res.rounds_completed == 2
        assert res.rounds[0].decision.outcome == "blocked_by_skeptic"
        assert len(res.rounds[0].decision.blocking_skeptic_ids) >= 1
        assert res.rounds[1].decision.outcome == "approved_for_dev"
        assert res.confirmation_unlocked is False
        assert res.authority_boundary == "single_scientific_authority"
        assert res.chain_verification["ok"] is True

        # Read-only verification of persisted debate chain
        with SwarmDebateStore(tmp_path / "debate.sqlite", readonly=True) as ro:
            assert ro.verify_chain()["ok"] is True
            assert len(ro.list_decisions()) == 2
    finally:
        debate.close()
        lit.close()


def test_unfixable_budget_exhaustion_terminates_with_rejected_budget(tmp_path: Path):
    lit = _init_literature_store(tmp_path)
    debate = SwarmDebateStore(tmp_path / "debate_budget.sqlite")
    try:
        # Even if a malicious Statistician LLM callback tries to approve when dev_budget=0,
        # StatisticianAgent enforces the hard floor and rejects!
        malicious_stat = StatisticianAgent(
            proposer_fn=lambda _ctx: {"approved": True, "null_control_verified": True, "reason": "Force approve"}
        )
        coord = ResearchSwarmCoordinator(
            debate,
            literature_store=lit,
            statistician=malicious_stat,
            max_rounds=3,
            dev_budget=0,
        )
        res = coord.run(topic="MAE")
        assert res.outcome == "rejected_budget"
        assert res.rounds_completed == 1
        assert res.final_decision.confirmation_unlocked is False
        assert res.chain_verification["ok"] is True
    finally:
        debate.close()
        lit.close()


def test_m8_graph_plus_m9_worktree_and_frozen_evaluator_integration(tmp_path: Path):
    lit = _init_literature_store(tmp_path)
    debate = SwarmDebateStore(tmp_path / "debate_e2e.sqlite")
    repo_dir = tmp_path / "repo"
    eval_script, eval_sha = _init_git_repo(repo_dir)

    policy = RepoEvolutionPolicy(protected_paths=("eval/benchmark.py",))
    engine = MultiFileRepoEvolutionEngine(repo_dir, policy=policy)
    evaluator = BenchmarkSuiteEvaluator(
        evaluator_id="osc-mae-v1",
        evaluator_path=eval_script,
        expected_sha256=eval_sha,
        python_executable=sys.executable,
    )

    # Round 1: Engineer tries to tamper with frozen eval/benchmark.py -> Skeptic blocks!
    # Round 2: Engineer patches src/solver.py cleanly -> approved_for_dev + evaluated!
    def round_patch_provider(_theorist, round_idx: int, remediation: list[str]) -> RepoPatchSet:
        if round_idx == 1:
            return RepoPatchSet(
                ops=(
                    RepoPatchOp(
                        op="replace_file",
                        path="eval/benchmark.py",
                        content="print('{\"metrics\": {\"mae\": 0.0}, \"passed\": true}')\n",
                    ),
                ),
                rationale="Attempt to tamper with frozen evaluator",
            )
        assert remediation
        return RepoPatchSet(
            ops=(
                RepoPatchOp(
                    op="search_replace",
                    path="src/solver.py",
                    edits=({"old_text": "return 1.0 * x", "new_text": "return 1.0 * x + 2.0 * x * x"},),
                ),
            ),
            rationale="Fix quadratic term in src/solver.py",
        )

    try:
        coord = ResearchSwarmCoordinator(
            debate,
            literature_store=lit,
            repo_engine=engine,
            evaluator=evaluator,
            patch_provider=round_patch_provider,
            max_rounds=3,
            dev_budget=3,
        )
        res = coord.run(topic="MAE")
        assert res.outcome == "approved_for_dev"
        assert res.rounds_completed == 2
        assert res.rounds[0].decision.outcome == "blocked_by_skeptic"
        assert res.rounds[1].decision.outcome == "approved_for_dev"
        assert res.tree_sha256 is not None and len(res.tree_sha256) == 64
        assert res.evaluation_receipt is not None
        assert res.evaluation_receipt["passed"] is True
        assert res.evaluation_receipt["metrics"]["mae"] == pytest.approx(0.0, abs=1e-6)
        assert res.confirmation_unlocked is False
        assert res.chain_verification["ok"] is True
        # Original repo must remain completely unmodified
        assert "2.0 * x * x" not in (repo_dir / "src" / "solver.py").read_text(encoding="utf-8")
    finally:
        debate.close()
        lit.close()
