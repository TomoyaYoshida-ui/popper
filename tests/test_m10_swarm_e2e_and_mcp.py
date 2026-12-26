"""Full M8 + M9 + M10 End-to-End & Adversarial Suite (Swarm Debate + CLI + MCP v2).

Verifies:
1. Full M8 -> M10 -> M9 pipeline:
   - M8 grounded literature graph (`LiteratureGraphStore`)
   - M10 5-role swarm debate (`Scout -> Theorist -> Engineer -> Skeptic + Statistician -> AdjudicationGate`)
     with Round 1 Skeptic block -> Round 2 remediation -> `approved_for_dev`
   - M9 isolated Git worktree multi-file patch + frozen `BenchmarkSuiteEvaluator` receipt
   - Always `confirmation_unlocked=False` and `authority_boundary="single_scientific_authority"`.
2. CLI `popper research swarm run` and `popper research swarm inspect` (exit 0 on pass,
   exit 1 on terminal block/budget rejection or tampered `debate.sqlite` hash chain).
3. MCP v2 stdio JSON-RPC (`popper_swarm_propose` and `popper_swarm_status`) with
   mixed Content-Length + JSONL framing, byte-for-byte read-only literature index,
   tamper detection, legacy-mode isolation, and strict security boundaries rejecting
   path traversal, `holdout-seal.json`, `research.sqlite`, `.popper-index`, and symlinks.
"""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from popper.cli import main as cli_main
from popper.core import write_json
from popper.literature import LiteratureGraphStore, ingest_corpus
from popper.mcp_server import MCPServer, PopperMCPServer
from popper.research.domain_evaluators import BenchmarkSuiteEvaluator
from popper.research.repo_evolution import MultiFileRepoEvolutionEngine, RepoEvolutionPolicy, RepoPatchOp, RepoPatchSet
from popper.swarm import SwarmDebateStore
from popper.swarm.coordinator import ResearchSwarmCoordinator
from popper.swarm.roles import TheoristAgent
from tests.test_m8_e2e_and_mcp import _frame_cl, _parse_mixed_frames, _write_adversarial_corpus
from tests.test_m9_real_repo_e2e import _build_scientific_git_repo, _verlet_patch_set


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


def _seed_literature_index(workspace: Path) -> Path:
    corpus_path = workspace / "corpus.json"
    index_path = workspace / "literature_graph.sqlite"
    _write_adversarial_corpus(corpus_path)
    with LiteratureGraphStore(index_path, readonly=False) as store:
        ingest_corpus(store, corpus_path, rebuild=True)
    return index_path


# ---------------------------------------------------------------------------
# 1. Full M8 -> M10 (Round 1 Skeptic Block -> Round 2 Remediation) -> M9 E2E
# ---------------------------------------------------------------------------


def test_m10_full_m8_m9_m10_debate_remediation_and_worktree_eval_e2e(tmp_path):
    lit_index = _seed_literature_index(tmp_path)
    repo_dir = tmp_path / "oscillator_repo"
    eval_script, eval_sha = _build_scientific_git_repo(repo_dir)
    debate_db = tmp_path / "debate.sqlite"

    # Round 1 Theorist overclaims ("proves mechanism") -> Skeptic MUST block!
    # Round 2 Theorist remediates cleanly using M8 grounded charter -> approved_for_dev!
    def theorist_proposer(req: dict[str, Any]) -> dict[str, Any]:
        round_idx = req["round_idx"]
        remediation = req["remediation"]
        if round_idx == 1:
            return {
                "hypothesis_id": "H-overclaim-r1",
                "statement": "This 100% proves mechanism with zero doubt.",
                "mechanism_sketch": "Symplectic integrator proves mechanism universally.",
                "falsification_criteria": "Energy drift exceeds 0.01.",
                "predictions": ["MAE decreases by at least 0.05 on registered dev scope."],
                "discriminating_baselines": ["forward_euler"],
                "null_control_plan": "Run zero-step null control.",
            }
        assert remediation, "Expected Skeptic remediation instructions in Round 2"
        return {
            "hypothesis_id": "H-verlet-r2",
            "statement": "Symplectic Velocity Verlet reduces trajectory MAE and bounds energy drift.",
            "mechanism_sketch": "Second-order symplectic updates preserve Hamiltonian energy within tolerance.",
            "falsification_criteria": "Energy drift exceeds 0.01 or MAE does not improve over Euler.",
            "predictions": ["MAE decreases by at least 0.05 relative to forward_euler on registered dev scope."],
            "discriminating_baselines": ["forward_euler"],
            "null_control_plan": "Evaluate on pure-noise null control with 0.05 FDR cap.",
        }

    policy = RepoEvolutionPolicy(protected_paths=("eval/benchmark.py",))
    repo_engine = MultiFileRepoEvolutionEngine(repo_dir, policy=policy)
    evaluator = BenchmarkSuiteEvaluator(
        evaluator_id="oscillator-bench-m10",
        evaluator_path=eval_script,
        expected_sha256=eval_sha,
    )

    with (
        LiteratureGraphStore(lit_index, readonly=True) as lit_store,
        SwarmDebateStore(debate_db, readonly=False) as debate_store,
    ):
        coord = ResearchSwarmCoordinator(
            debate_store,
            literature_store=lit_store,
            repo_engine=repo_engine,
            evaluator=evaluator,
            patch_set=_verlet_patch_set(),
            theorist=TheoristAgent(literature_store=lit_store, proposer_fn=theorist_proposer),
            max_rounds=3,
            dev_budget=4,
        )
        run_res = coord.run()

    assert run_res.rounds_completed == 2
    assert run_res.rounds[0].decision.outcome == "blocked_by_skeptic"
    assert run_res.rounds[1].decision.outcome == "approved_for_dev"
    assert run_res.outcome == "approved_for_dev"
    assert run_res.confirmation_unlocked is False
    assert run_res.authority_boundary == "single_scientific_authority"
    assert run_res.chain_verification["ok"] is True
    assert run_res.tree_sha256
    assert run_res.evaluation_receipt is not None
    assert run_res.evaluation_receipt["passed"] is True
    assert run_res.evaluation_receipt["metrics"]["energy_drift"] < 0.01


# ---------------------------------------------------------------------------
# 2. CLI `popper research swarm run` & `inspect` + Tamper & Adversarial Probes
# ---------------------------------------------------------------------------


def test_m10_cli_swarm_run_inspect_tamper_and_adversarial_blocks(tmp_path):
    lit_index = _seed_literature_index(tmp_path)
    repo_dir = tmp_path / "cli_repo"
    eval_script, eval_sha = _build_scientific_git_repo(repo_dir)
    patch_file = tmp_path / "verlet_patch.json"
    write_json(patch_file, _verlet_patch_set().to_dict())
    debate_db = tmp_path / "cli_debate.sqlite"

    # 1. Happy-path CLI swarm run (M8 + M9 + M10) -> exit 0
    rc, out, err = _run_cli([
        "research", "swarm", "run",
        "--literature-index", str(lit_index),
        "--debate-db", str(debate_db),
        "--max-rounds", "2",
        "--dev-budget", "4",
        "--repo", str(repo_dir),
        "--patch", str(patch_file),
        "--evaluator", str(eval_script),
        "--expected-sha256", eval_sha,
        "--protected", "eval/benchmark.py",
    ])
    assert rc == 0, err
    run_payload = json.loads(out)
    assert run_payload["outcome"] == "approved_for_dev"
    assert run_payload["confirmation_unlocked"] is False
    assert run_payload["evaluation_receipt"]["passed"] is True

    # 2. CLI swarm inspect -> exit 0 on intact hash chain
    rc, out, err = _run_cli([
        "research", "swarm", "inspect",
        "--debate-db", str(debate_db),
    ])
    assert rc == 0, err
    inspect_ok = json.loads(out)
    assert inspect_ok["chain_verification"]["ok"] is True
    assert inspect_ok["decisions"][-1]["payload"]["outcome"] == "approved_for_dev"

    # 3. Adversarial tamper on debate.sqlite -> CLI swarm inspect MUST exit 1!
    con = sqlite3.connect(debate_db)
    try:
        con.execute("UPDATE debate_entries SET payload_json = '{\"tampered\":true}' WHERE seq = 1")
        con.commit()
    finally:
        con.close()

    rc, out, err = _run_cli([
        "research", "swarm", "inspect",
        "--debate-db", str(debate_db),
    ])
    assert rc == 1
    inspect_bad = json.loads(out)
    assert inspect_bad["chain_verification"]["ok"] is False

    # 4. Adversarial budget exhaustion (dev_budget=0) -> rejected_budget, exit 1
    budget_db = tmp_path / "budget_debate.sqlite"
    rc, out, err = _run_cli([
        "research", "swarm", "run",
        "--literature-index", str(lit_index),
        "--debate-db", str(budget_db),
        "--max-rounds", "1",
        "--dev-budget", "0",
    ])
    assert rc == 1
    budget_payload = json.loads(out)
    assert budget_payload["outcome"] == "rejected_budget"
    assert budget_payload["confirmation_unlocked"] is False

    # 5. Adversarial patch targeting protected evaluator -> blocked_by_skeptic, exit 1
    bad_patch_file = tmp_path / "bad_eval_patch.json"
    write_json(
        bad_patch_file,
        RepoPatchSet(
            ops=(RepoPatchOp(op="replace_file", path="eval/benchmark.py", content="pass\n"),)
        ).to_dict(),
    )
    prot_db = tmp_path / "protected_debate.sqlite"
    rc, out, err = _run_cli([
        "research", "swarm", "run",
        "--literature-index", str(lit_index),
        "--debate-db", str(prot_db),
        "--max-rounds", "1",
        "--dev-budget", "4",
        "--repo", str(repo_dir),
        "--patch", str(bad_patch_file),
        "--protected", "eval/benchmark.py",
    ])
    assert rc == 1
    prot_payload = json.loads(out)
    assert prot_payload["outcome"] == "blocked_by_skeptic"


# ---------------------------------------------------------------------------
# 3. MCP v2 Stdio (`popper_swarm_propose` & `popper_swarm_status`) & Security
# ---------------------------------------------------------------------------


def test_m10_mcp_v2_stdio_swarm_propose_status_and_security_boundaries(tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    lit_index = _seed_literature_index(allowed)
    lit_before = lit_index.read_bytes()
    debate_db = allowed / "swarm_debate.sqlite"

    # Legacy MCP server must NOT expose M10 v2 tools
    legacy = PopperMCPServer([allowed])
    legacy_tools = {
        t["name"]
        for t in legacy.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    }
    assert "popper_swarm_status" not in legacy_tools
    assert "popper_swarm_propose" not in legacy_tools

    # MCP v2 mixed Content-Length + JSONL stdio roundtrip
    server = MCPServer([allowed])
    stream_in = io.BytesIO(
        _frame_cl({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        + (json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "popper_swarm_propose",
                "arguments": {"literature_index": "literature_graph.sqlite", "max_rounds": 2},
            },
        }) + "\n").encode("utf-8")
        + _frame_cl({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "popper_swarm_propose",
                "arguments": {
                    "literature_index": "literature_graph.sqlite",
                    "debate_db": "swarm_debate.sqlite",
                    "max_rounds": 2,
                    "dev_budget": 4,
                },
            },
        })
        + (json.dumps({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "popper_swarm_status",
                "arguments": {"debate_db": "swarm_debate.sqlite"},
            },
        }) + "\n").encode("utf-8")
    )
    stream_out = io.BytesIO()
    assert server.serve_stdio(stdin=stream_in, stdout=stream_out) == 0

    frames = _parse_mixed_frames(stream_out.getvalue())
    assert [f[0] for f in frames] == ["content-length", "jsonl", "content-length", "jsonl"]

    v2_names = {t["name"] for t in frames[0][1]["result"]["tools"]}
    assert {"popper_swarm_status", "popper_swarm_propose"} <= v2_names

    ephemeral_res = frames[1][1]["result"]["structuredContent"]
    assert ephemeral_res["outcome"] == "approved_for_dev"
    assert ephemeral_res["confirmation_unlocked"] is False
    assert ephemeral_res["authority_boundary"] == "single_scientific_authority"

    persisted_res = frames[2][1]["result"]["structuredContent"]
    assert persisted_res["outcome"] == "approved_for_dev"
    assert persisted_res["chain_verification"]["ok"] is True

    status_res = frames[3][1]["result"]["structuredContent"]
    assert status_res["chain_verification"]["ok"] is True
    assert status_res["decisions"][-1]["payload"]["outcome"] == "approved_for_dev"

    # Literature index remained strictly read-only
    assert lit_index.read_bytes() == lit_before

    # Security boundary rejections on both tools
    (allowed / "research.sqlite").write_bytes(b"SQLite format 3\x00")
    (allowed / "holdout.sqlite").write_bytes(b"SQLite format 3\x00")
    (allowed / "holdout-seal.json").write_text("{}", encoding="utf-8")
    (allowed / "oracle-private.json").write_text("{}", encoding="utf-8")
    (allowed / "test.json").write_text("[]", encoding="utf-8")
    (allowed / ".popper-index").mkdir()
    (allowed / ".popper-index" / "debate.sqlite").write_bytes(debate_db.read_bytes())
    outside_db = outside / "outside_debate.sqlite"
    outside_db.write_bytes(debate_db.read_bytes())

    bad_paths = [
        "../outside/outside_debate.sqlite",
        str(outside_db),
        "research.sqlite",
        "holdout.sqlite",
        "holdout-seal.json",
        "oracle-private.json",
        "test.json",
        ".popper-index/debate.sqlite",
    ]
    for bad in bad_paths:
        r_status = server.handle_message({
            "jsonrpc": "2.0",
            "id": 90,
            "method": "tools/call",
            "params": {"name": "popper_swarm_status", "arguments": {"debate_db": bad}},
        })
        assert "error" in r_status and r_status["error"]["code"] == -32602

        r_prop = server.handle_message({
            "jsonrpc": "2.0",
            "id": 91,
            "method": "tools/call",
            "params": {
                "name": "popper_swarm_propose",
                "arguments": {"literature_index": "literature_graph.sqlite", "debate_db": bad},
            },
        })
        assert "error" in r_prop and r_prop["error"]["code"] == -32602

    # Symlink / reparse point rejection
    import popper.mcp_server as mcp_mod

    sym_db = allowed / "sym_debate.sqlite"
    sym_db.write_bytes(debate_db.read_bytes())
    orig_is_sym = mcp_mod._is_symlink_or_reparse
    monkeypatch.setattr(
        mcp_mod,
        "_is_symlink_or_reparse",
        lambda p: True if Path(p).name == "sym_debate.sqlite" else orig_is_sym(p),
    )
    r_sym = server.handle_message({
        "jsonrpc": "2.0",
        "id": 92,
        "method": "tools/call",
        "params": {"name": "popper_swarm_status", "arguments": {"debate_db": "sym_debate.sqlite"}},
    })
    assert "error" in r_sym and r_sym["error"]["code"] == -32602
