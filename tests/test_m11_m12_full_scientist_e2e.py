"""Full Scientist Capstone E2E & Adversarial Suite (M8 -> M10 -> M9 -> M11 -> M12).

Chains the entire autonomous scientific discovery stack end-to-end:
1. M8: Ingest multi-paper fulltext corpus -> verify real cross-paper contradiction.
2. M10: 5-role research swarm debate (Skeptic blocks Round 1 overclaim ->
   remediated Round 2 -> `approved_for_dev`, `confirmation_unlocked=False`).
3. M9: Isolated Git worktree multi-file evolution + frozen `BenchmarkSuiteEvaluator`
   and `ConservationInvariantEvaluator` receipts.
4. M11: Compile causal DAG `MechanisticProgram` -> 4-class `DiscriminatingTestBattery`
   -> adjudicate `mechanistically_corroborated_within_tested_interventions`
   (and negative-control failure -> `confounded`), via both Python API and CLI.
5. M12: Compile `PaperDocument` bound to M8 `FT-*`/`span_sha256`, M9 `EvaluationReceipt`,
   and M11 `MechanismVerdict` -> LaTeX + Markdown + `paper-manifest.json` -> offline
   CLI `paper verify` (exit 0) -> 1-byte `.tex` tamper rejected (exit 1) ->
   `AdversarialPeerReviewer` accepts verified paper (exit 0) AND generates
   `FollowUpDesignRequest(execution_ready=False)` on an incomplete paper (exit 1).
6. MCP v2 stdio tests for `popper_compile_mechanism`, `popper_compile_paper`, and
   `popper_verify_paper` (15 v2 tools total, legacy isolation, and security boundary
   rejections for traversal, outside-root, holdout/protected SQLite, and symlinks).
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
from pathlib import Path
from typing import Any

import pytest

from popper.cli import main as cli_main
from popper.core import write_json
from popper.literature import LiteratureGraphStore, ingest_corpus
from popper.mcp_server import MCPServer, PopperMCPServer
from popper.mechanism import (
    CausalEdge,
    CausalNode,
    InterventionCompiler,
    InterventionTestResult,
    MechanismAdjudicator,
    MechanisticProgram,
)
from popper.paper import (
    BoundCitation,
    BoundMechanismVerdict,
    BoundMetricValue,
    BoundTable,
    PaperDocument,
    PaperSection,
)
from popper.research.domain_evaluators import (
    BenchmarkSuiteEvaluator,
    ConservationInvariantEvaluator,
)
from popper.research.repo_evolution import MultiFileRepoEvolutionEngine, RepoEvolutionPolicy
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


def _build_oscillator_mechanism_program(span_shas: list[str]) -> MechanisticProgram:
    return MechanisticProgram(
        program_id="PROG-oscillator-symplectic",
        title="Symplectic Velocity Verlet Hamiltonian Conservation Mechanism",
        claim_statement="Replacing forward Euler with symplectic Velocity Verlet bounds energy drift and reduces trajectory MAE.",
        nodes=[
            CausalNode(node_id="integrator_symplectic", label="Symplectic Verlet Step", role="intervention"),
            CausalNode(node_id="energy_stability", label="Hamiltonian Energy Stability", role="mediator"),
            CausalNode(node_id="trajectory_mae", label="Trajectory MAE", role="outcome"),
            CausalNode(node_id="random_seed", label="Seed Confounder", role="confounder"),
        ],
        edges=[
            CausalEdge(
                source="integrator_symplectic",
                target="energy_stability",
                sign="positive",
                description="Symplectic half-step momentum update bounds Hamiltonian energy drift.",
            ),
            CausalEdge(
                source="energy_stability",
                target="trajectory_mae",
                sign="negative",
                description="Bounded energy drift reduces phase/amplitude trajectory error.",
            ),
        ],
        invariants=["|E(t) - E(0)| <= 0.01 across 200 steps"],
        rival_mechanism_id="PROG-euler-baseline",
        literature_span_sha256s=span_shas,
    )


def _build_bound_paper_document(
    *,
    claim_row: dict[str, Any],
    ft_id: str,
    eval_receipt: dict[str, Any],
    verdict_dict: dict[str, Any] | None,
    include_ablation_mention: bool = True,
) -> PaperDocument:
    receipt_sha = hashlib.sha256(
        json.dumps(eval_receipt, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    mae_metric = BoundMetricValue(
        metric_id="M_VERLET_MAE",
        label="Velocity Verlet MAE",
        value=float(eval_receipt["metrics"]["mae"]),
        unit="rad",
        claim_id="CLM-OSC-001",
        observation_id="OBS-OSC-DEV-001",
        receipt_sha256=receipt_sha,
    )
    drift_metric = BoundMetricValue(
        metric_id="M_ENERGY_DRIFT",
        label="Max Energy Drift",
        value=float(eval_receipt["metrics"]["energy_drift"]),
        unit="J",
        claim_id="CLM-OSC-002",
        observation_id="OBS-OSC-DEV-001",
        receipt_sha256=receipt_sha,
    )
    cite = BoundCitation(
        cite_key="alpha2022",
        ft_id=ft_id,
        claim_id=claim_row["claim_id"],
        span_sha256=claim_row["span_sha256"],
        verbatim_excerpt=claim_row["quote"],
    )
    table = BoundTable(
        table_id="T_OSC_RESULTS",
        caption="Frozen independent evaluator metrics on the evolved symplectic repository.",
        headers=["Metric", "Value"],
        rows=[
            ["Trajectory MAE", mae_metric],
            ["Max Energy Drift", drift_metric],
        ],
    )
    exp_prose = (
        "Our symplectic candidate achieves trajectory error [[metric:M_VERLET_MAE]] "
        "and bounded Hamiltonian drift [[metric:M_ENERGY_DRIFT]] under the frozen evaluator. "
        + (
            "Targeted ablation and negative control checks confirm all required discriminating interventions passed."
            if include_ablation_mention
            else "Initial dev observations are reported here."
        )
    )
    return PaperDocument(
        paper_id="PAPER-M12-CAPSTONE",
        title="Evidence-Grounded Symplectic Integration Under Single Scientific Authority",
        authors=["Popper Research Agent"],
        sections=[
            PaperSection(
                section_id="sec_abs",
                heading="Abstract",
                kind="abstract",
                prose="We evaluate symplectic Velocity Verlet integration, achieving [[metric:M_VERLET_MAE]] and [[metric:M_ENERGY_DRIFT]].",
                metrics=[mae_metric, drift_metric],
            ),
            PaperSection(
                section_id="sec_rel",
                heading="Related Work",
                kind="related_work",
                prose="Prior work documented short-context gains [[cite:alpha2022]] while highlighting regime shift gaps.",
                citations=[cite],
            ),
            PaperSection(
                section_id="sec_exp",
                heading="Experiments",
                kind="experiments",
                prose=exp_prose,
                metrics=[mae_metric, drift_metric],
                tables=[table],
            ),
            PaperSection(
                section_id="sec_lim",
                heading="Limitations",
                kind="limitations",
                prose="Results are corroborated only within the tested intervention battery and registered dev scope; holdout confirmation remains gated.",
            ),
        ],
        mechanism_verdict=(
            BoundMechanismVerdict(
                program_id=verdict_dict["program_id"],
                battery_id=verdict_dict["battery_id"],
                mechanism_status=verdict_dict["mechanism_status"],
                verdict_sha256=verdict_dict["verdict_sha256"],
            )
            if verdict_dict is not None
            else None
        ),
    )


# ---------------------------------------------------------------------------
# 1. Full Scientist Capstone E2E (M8 -> M10 -> M9 -> M11 -> M12 + CLI)
# ---------------------------------------------------------------------------


def test_full_scientist_capstone_m8_to_m12_end_to_end(tmp_path):
    # --- M8: Literature graph with verified cross-paper contradiction ---
    corpus_path = tmp_path / "corpus.json"
    lit_index = tmp_path / "literature_graph.sqlite"
    _write_adversarial_corpus(corpus_path)
    with LiteratureGraphStore(lit_index, readonly=False) as lit_store:
        ingest_summary = ingest_corpus(lit_store, corpus_path, rebuild=True)
        assert ingest_summary["claims_grounded"] == 3
        assert ingest_summary["claims_quarantined"] == 2
        contradictions = lit_store.find_contradictions(verified_only=True)
        assert any(c["contradiction_id"] == "CTR-SPARSE-SHIFT" for c in contradictions)
        grounded_claim = lit_store.get_claim("CLM-A-SPARSE-WINS").to_dict()
        paper_a = lit_store.get_paper("P-2022-A").to_dict()
        ft_id = paper_a["ft_id"]
        assert ft_id

    # --- M9 + M10: Multi-module Git repo + 5-role swarm debate (Round 1 block -> Round 2 pass) ---
    repo_dir = tmp_path / "oscillator_repo"
    eval_script, eval_sha = _build_scientific_git_repo(repo_dir)
    debate_db = tmp_path / "debate.sqlite"

    def theorist_fn(req: dict[str, Any]) -> dict[str, Any]:
        if req["round_idx"] == 1:
            return {
                "hypothesis_id": "H-overclaim",
                "statement": "This 100% proves mechanism with certainty.",
                "mechanism_sketch": "Proves mechanism everywhere.",
                "falsification_criteria": "Drift exceeds tolerance.",
                "predictions": ["MAE improves on dev."],
                "discriminating_baselines": ["forward_euler"],
                "null_control_plan": "Null control run.",
            }
        assert req["remediation"]
        return {
            "hypothesis_id": "H-verlet-verified",
            "statement": "Symplectic Velocity Verlet reduces trajectory MAE and bounds energy drift.",
            "mechanism_sketch": "Symplectic half-step updates preserve Hamiltonian energy.",
            "falsification_criteria": "Energy drift exceeds 0.01 or MAE does not improve.",
            "predictions": ["MAE decreases by at least 0.05 relative to forward_euler on registered dev scope."],
            "discriminating_baselines": ["forward_euler"],
            "null_control_plan": "Null control with 0.05 FDR cap.",
        }

    policy = RepoEvolutionPolicy(protected_paths=("eval/benchmark.py",))
    repo_engine = MultiFileRepoEvolutionEngine(repo_dir, policy=policy)
    bench_eval = BenchmarkSuiteEvaluator(
        evaluator_id="capstone-bench",
        evaluator_path=eval_script,
        expected_sha256=eval_sha,
    )
    cons_eval = ConservationInvariantEvaluator(
        evaluator_id="capstone-cons",
        invariants=[
            {"name": "energy_conservation", "kind": "conservation", "field": "energy", "tol": 0.01},
            {"name": "trajectory_finite", "kind": "finite", "field": "q"},
        ],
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
            evaluator=bench_eval,
            patch_set=_verlet_patch_set(),
            theorist=TheoristAgent(literature_store=lit_store, proposer_fn=theorist_fn),
            max_rounds=3,
            dev_budget=4,
            keep_worktree=True,
        )
        swarm_res = coord.run()

    try:
        assert swarm_res.rounds_completed == 2
        assert swarm_res.rounds[0].decision.outcome == "blocked_by_skeptic"
        assert swarm_res.outcome == "approved_for_dev"
        assert swarm_res.confirmation_unlocked is False
        assert swarm_res.evaluation_receipt is not None and swarm_res.evaluation_receipt["passed"] is True

        cons_receipt = cons_eval.evaluate(swarm_res.worktree_path, candidate_tree_sha256=swarm_res.tree_sha256 or "")
        assert cons_receipt.passed is True
    finally:
        if swarm_res.worktree_path:
            repo_engine.cleanup_worktree(Path(swarm_res.worktree_path))

    # --- M11: Mechanism compile + adjudicate via CLI (corroborated vs confounded) ---
    program = _build_oscillator_mechanism_program([grounded_claim["span_sha256"]])
    prog_path = tmp_path / "program.json"
    battery_path = tmp_path / "battery.json"
    write_json(prog_path, program.to_dict())

    rc, out, err = _run_cli([
        "research", "mechanism", "compile",
        "--program", str(prog_path),
        "--out", str(battery_path),
    ])
    assert rc == 0, err
    battery_dict = json.loads(out)
    assert len(battery_dict["tests"]) >= 4

    all_pass_results = [
        InterventionTestResult(test_id=t["test_id"], kind=t["kind"], passed=True, metric_delta=0.1).to_dict()
        for t in battery_dict["tests"]
    ]
    results_pass_path = tmp_path / "results_pass.json"
    verdict_path = tmp_path / "verdict.json"
    write_json(results_pass_path, all_pass_results)

    rc, out, err = _run_cli([
        "research", "mechanism", "adjudicate",
        "--battery", str(battery_path),
        "--results", str(results_pass_path),
        "--out", str(verdict_path),
    ])
    assert rc == 0, err
    verdict_dict = json.loads(out)
    assert verdict_dict["mechanism_status"] == "mechanistically_corroborated_within_tested_interventions"

    # Negative-control failure -> confounded (exit 1)
    confounded_results = [
        {**r, "passed": (False if r["kind"] == "negative_control" else True)}
        for r in all_pass_results
    ]
    results_conf_path = tmp_path / "results_confounded.json"
    write_json(results_conf_path, confounded_results)
    rc, out, err = _run_cli([
        "research", "mechanism", "adjudicate",
        "--battery", str(battery_path),
        "--results", str(results_conf_path),
    ])
    assert rc == 1
    assert json.loads(out)["mechanism_status"] == "confounded"

    # --- M12: Proof-Carrying Paper compile -> verify -> tamper -> peer review via CLI ---
    paper_doc = _build_bound_paper_document(
        claim_row=grounded_claim,
        ft_id=ft_id,
        eval_receipt=swarm_res.evaluation_receipt,
        verdict_dict=verdict_dict,
    )
    doc_path = tmp_path / "paper_doc.json"
    paper_dir = tmp_path / "compiled_paper"
    write_json(doc_path, paper_doc.to_dict())

    rc, out, err = _run_cli([
        "research", "paper", "compile",
        "--doc", str(doc_path),
        "--out-dir", str(paper_dir),
        "--literature-index", str(lit_index),
    ])
    assert rc == 0, err
    comp_res = json.loads(out)
    assert comp_res["ok"] is True
    assert (paper_dir / "manuscript.tex").is_file()
    assert (paper_dir / "manuscript.md").is_file()
    assert (paper_dir / "paper-manifest.json").is_file()

    # Offline verify -> exit 0
    rc, out, err = _run_cli([
        "research", "paper", "verify",
        "--paper-dir", str(paper_dir),
        "--literature-index", str(lit_index),
    ])
    assert rc == 0, err
    assert json.loads(out)["ok"] is True

    # Adversarial peer review on verified paper -> accept_verified (exit 0)
    rc, out, err = _run_cli([
        "research", "paper", "review",
        "--paper-dir", str(paper_dir),
        "--literature-index", str(lit_index),
    ])
    assert rc == 0, err
    rev_ok = json.loads(out)
    assert rev_ok["decision"] == "accept_verified"
    assert rev_ok["verification_ok"] is True

    # 1-byte tamper on manuscript.tex -> paper verify MUST exit 1!
    tex_path = paper_dir / "manuscript.tex"
    orig_tex = tex_path.read_bytes()
    tex_path.write_bytes(orig_tex + b" ")
    rc, out, err = _run_cli([
        "research", "paper", "verify",
        "--paper-dir", str(paper_dir),
        "--literature-index", str(lit_index),
    ])
    assert rc == 1
    assert json.loads(out)["ok"] is False
    tex_path.write_bytes(orig_tex)  # restore

    # Incomplete paper (no mechanism_verdict) -> peer review routes FollowUpDesignRequest (exit 1)
    incomplete_doc = _build_bound_paper_document(
        claim_row=grounded_claim,
        ft_id=ft_id,
        eval_receipt=swarm_res.evaluation_receipt,
        verdict_dict=None,
        include_ablation_mention=False,
    )
    inc_doc_path = tmp_path / "incomplete_doc.json"
    inc_paper_dir = tmp_path / "incomplete_paper"
    write_json(inc_doc_path, incomplete_doc.to_dict())
    rc, out, err = _run_cli([
        "research", "paper", "compile",
        "--doc", str(inc_doc_path),
        "--out-dir", str(inc_paper_dir),
        "--literature-index", str(lit_index),
    ])
    assert rc == 0, err
    rc, out, err = _run_cli([
        "research", "paper", "review",
        "--paper-dir", str(inc_paper_dir),
        "--literature-index", str(lit_index),
    ])
    assert rc == 1
    rev_inc = json.loads(out)
    assert rev_inc["decision"] in {"major_revision", "reject"}
    assert rev_inc["follow_up_requests"]
    assert all(req["execution_ready"] is False for req in rev_inc["follow_up_requests"])
    assert all(req["status"] == "proposed_unregistered" for req in rev_inc["follow_up_requests"])


# ---------------------------------------------------------------------------
# 2. MCP v2 Stdio (`popper_compile_mechanism`, `popper_compile_paper`, `popper_verify_paper`)
# ---------------------------------------------------------------------------


def test_m11_m12_mcp_v2_stdio_tools_and_security_boundaries(tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    corpus_path = allowed / "corpus.json"
    lit_index = allowed / "literature_graph.sqlite"
    _write_adversarial_corpus(corpus_path)
    with LiteratureGraphStore(lit_index, readonly=False) as lit_store:
        ingest_corpus(lit_store, corpus_path, rebuild=True)
        grounded_claim = lit_store.get_claim("CLM-A-SPARSE-WINS").to_dict()
        ft_id = lit_store.get_paper("P-2022-A").to_dict()["ft_id"]

    lit_before = lit_index.read_bytes()

    # Legacy MCP server must NOT expose M11/M12 v2 tools
    legacy = PopperMCPServer([allowed])
    legacy_tools = {
        t["name"]
        for t in legacy.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    }
    assert "popper_compile_mechanism" not in legacy_tools
    assert "popper_compile_paper" not in legacy_tools
    assert "popper_verify_paper" not in legacy_tools

    program = _build_oscillator_mechanism_program([grounded_claim["span_sha256"]])
    battery = InterventionCompiler().compile(program)
    verdict = MechanismAdjudicator().adjudicate(
        battery,
        [InterventionTestResult(test_id=t.test_id, kind=t.kind, passed=True) for t in battery.tests],
    )
    fake_receipt = {"metrics": {"mae": 0.002, "energy_drift": 0.0005}, "passed": True}
    doc = _build_bound_paper_document(
        claim_row=grounded_claim,
        ft_id=ft_id,
        eval_receipt=fake_receipt,
        verdict_dict=verdict.to_dict(),
    )

    server = MCPServer([allowed])
    stream_in = io.BytesIO(
        _frame_cl({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        + (json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "popper_compile_mechanism", "arguments": {"program": program.to_dict()}},
        }) + "\n").encode("utf-8")
        + _frame_cl({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "popper_compile_paper",
                "arguments": {
                    "doc": doc.to_dict(),
                    "out_dir": "paper_out",
                    "literature_index": "literature_graph.sqlite",
                },
            },
        })
        + (json.dumps({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "popper_verify_paper",
                "arguments": {
                    "paper_dir": "paper_out",
                    "literature_index": "literature_graph.sqlite",
                },
            },
        }) + "\n").encode("utf-8")
    )
    stream_out = io.BytesIO()
    assert server.serve_stdio(stdin=stream_in, stdout=stream_out) == 0

    frames = _parse_mixed_frames(stream_out.getvalue())
    assert [f[0] for f in frames] == ["content-length", "jsonl", "content-length", "jsonl"]

    v2_names = {t["name"] for t in frames[0][1]["result"]["tools"]}
    assert {"popper_compile_mechanism", "popper_compile_paper", "popper_verify_paper"} <= v2_names
    assert len(v2_names) == 15

    mech_res = frames[1][1]["result"]["structuredContent"]
    assert mech_res["battery_sha256"] == battery.battery_sha256

    comp_res = frames[2][1]["result"]["structuredContent"]
    assert comp_res["ok"] is True

    ver_res = frames[3][1]["result"]["structuredContent"]
    assert ver_res["ok"] is True

    # Read-only literature index untouched
    assert lit_index.read_bytes() == lit_before

    # Security boundary rejections
    (allowed / "research.sqlite").write_bytes(b"SQLite format 3\x00")
    (allowed / "holdout.sqlite").write_bytes(b"SQLite format 3\x00")
    (allowed / "holdout-seal.json").write_text("{}", encoding="utf-8")

    for bad_out in ("../outside/paper", str(outside / "paper")):
        r = server.handle_message({
            "jsonrpc": "2.0",
            "id": 80,
            "method": "tools/call",
            "params": {"name": "popper_compile_paper", "arguments": {"doc": doc.to_dict(), "out_dir": bad_out}},
        })
        assert "error" in r and r["error"]["code"] == -32602

    for bad_lit in ("research.sqlite", "holdout.sqlite", "holdout-seal.json", "../outside/lit.sqlite"):
        r = server.handle_message({
            "jsonrpc": "2.0",
            "id": 81,
            "method": "tools/call",
            "params": {
                "name": "popper_verify_paper",
                "arguments": {"paper_dir": "paper_out", "literature_index": bad_lit},
            },
        })
        assert "error" in r and r["error"]["code"] == -32602

    # Symlink / reparse point rejection on paper_dir
    import popper.mcp_server as mcp_mod

    orig_is_sym = mcp_mod._is_symlink_or_reparse
    monkeypatch.setattr(
        mcp_mod,
        "_is_symlink_or_reparse",
        lambda p: True if Path(p).name == "paper_out" else orig_is_sym(p),
    )
    r_sym = server.handle_message({
        "jsonrpc": "2.0",
        "id": 82,
        "method": "tools/call",
        "params": {"name": "popper_verify_paper", "arguments": {"paper_dir": "paper_out"}},
    })
    assert "error" in r_sym and r_sym["error"]["code"] == -32602
