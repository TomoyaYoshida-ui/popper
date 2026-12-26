"""Tests for strictly read-only M8–M12 Workbench HTTP API endpoints."""
from __future__ import annotations

import json
from pathlib import Path
import threading
import urllib.error
import urllib.request

import pytest

from popper.core import file_hash, initialize, write_json
from popper.literature import LiteratureGraphStore, ingest_corpus_bundle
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
    PaperDocument,
    PaperSection,
    ProofCarryingPaperCompiler,
)
from popper.research.charter import CharterFormulator, save_charter
from popper.server import Workstation
from popper.swarm import (
    AdjudicationGate,
    EngineerEnvelope,
    ScoutEnvelope,
    SkepticEnvelope,
    StatisticianEnvelope,
    SwarmDebateStore,
    TheoristEnvelope,
    make_envelope_id,
)


def _init_minimal_project(project: Path) -> Path:
    project.mkdir(parents=True, exist_ok=True)
    (project / "model.py").write_text("print('ok')\n", encoding="utf-8")
    write_json(project / "train.json", [{"id": "t1", "x": 1.0, "y": 1.0}])
    write_json(project / "dev.json", [{"id": "d1", "x": 2.0, "y": 4.0}])
    write_json(project / "test.json", [{"id": "e1", "x": 3.0, "y": 9.0}])
    write_json(
        project / "experiment.json",
        {
            "name": "workbench-api-test",
            "objective": "Verify read-only M8-M12 workbench API",
            "entrypoint": "model.py",
            "code_files": ["model.py"],
            "train": "train.json",
            "dev": "dev.json",
            "test": "test.json",
            "baseline": {"mode": "zero"},
            "candidates": [{"mode": "linear"}],
            "metric": {"name": "mae", "direction": "min"},
            "evaluator_id": "mae-v1",
            "seeds": [1],
            "budget": 1,
            "timeout_seconds": 15,
            "min_improvement": 0.05,
        },
    )
    initialize(project)
    return project


def _seed_m8_m12_artifacts(root: Path) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    # 1. M8 Literature Graph + Charter
    lit_db = root / "literature_graph.sqlite"
    quote_a = "Method Alpha achieves a 42% MAE reduction over linear baselines on shifted tasks."
    quote_b = "Method Alpha degrades under heavy-tailed noise relative to robust Huber regression."
    with LiteratureGraphStore(lit_db) as store:
        ingest_corpus_bundle(
            store,
            {
                "papers": [
                    {"paper_id": "P-A", "title": "Alpha Paper", "year": 2024, "access_tier": "fulltext", "fulltext": quote_a},
                    {"paper_id": "P-B", "title": "Beta Paper", "year": 2025, "access_tier": "fulltext", "fulltext": quote_b},
                ],
                "claims": [
                    {"claim_id": "CLM-A", "paper_id": "P-A", "claim_type": "finding", "statement": "Alpha reduces MAE.", "quote": quote_a},
                    {"claim_id": "CLM-B", "paper_id": "P-B", "claim_type": "finding", "statement": "Alpha degrades under heavy-tailed noise.", "quote": quote_b},
                ],
                "contradictions": [
                    {"contradiction_id": "CTR-1", "claim_a_id": "CLM-A", "claim_b_id": "CLM-B", "contradiction_type": "empirical_conflict", "summary": "Alpha conflicts under heavy-tailed noise."},
                ],
            },
            rebuild=True,
        )
        charter = CharterFormulator().propose(store)
        save_charter(charter, root / "charter.json")
        claim_a = store.get_claim("CLM-A")

    # 2. M10 Swarm Debate Store
    debate_db = root / "debate.sqlite"
    scout = ScoutEnvelope(
        envelope_id=make_envelope_id("scout", 1, {"t": "noise"}),
        round_idx=1,
        topic="heavy-tailed noise",
        gap_ids=["GAP-1"],
        claim_ids=["CLM-A", "CLM-B"],
        contradiction_ids=["CTR-1"],
        ft_ids=[claim_a.ft_id],
        span_sha256s=[claim_a.span_sha256],
        summary="Conflict found.",
    )
    theorist = TheoristEnvelope(
        envelope_id=make_envelope_id("theorist", 1, {"h": "H1"}),
        round_idx=1,
        scout_envelope_id=scout.envelope_id,
        hypothesis_id="H-swarm-1",
        statement="Huber quadratic reduces MAE.",
        mechanism_sketch="Bounded gradients.",
        falsification_criteria="Refuted if MAE gain <= 0.05.",
        predictions=[{"metric": "mae", "direction": "min", "threshold": 0.05, "scope": "dev"}],
        discriminating_baselines=["linear"],
        null_control_plan="Pure-noise null fixture abstention.",
    )
    engineer = EngineerEnvelope(
        envelope_id=make_envelope_id("engineer", 1, {"p": "P1"}),
        round_idx=1,
        theorist_envelope_id=theorist.envelope_id,
        patch_set_dict={"ops": []},
        target_files=["src/solver.py"],
        preflight_ok=True,
    )
    skeptic = SkepticEnvelope(
        envelope_id=make_envelope_id("skeptic", 1, {"v": "ok"}),
        round_idx=1,
        target_envelope_id=engineer.envelope_id,
        verdict="approve",
        severity="info",
        check_kind="clear",
    )
    statistician = StatisticianEnvelope(
        envelope_id=make_envelope_id("statistician", 1, {"m": 1}),
        round_idx=1,
        target_envelope_id=theorist.envelope_id,
        approved=True,
        dev_runs_planned=1,
        dev_runs_remaining=4,
        multiplicity_m_after=1,
        tau_eff=0.05,
        null_control_verified=True,
        reason="Budget OK.",
    )
    decision = AdjudicationGate().adjudicate(scout, theorist, engineer, [skeptic], statistician)
    with SwarmDebateStore(debate_db) as dstore:
        for env in (scout, theorist, engineer, skeptic, statistician):
            dstore.append_envelope(env)
        dstore.append_decision(decision)

    # 3. M11 Mechanism Program + Battery + Verdict
    prog = MechanisticProgram(
        program_id="PROG-API-1",
        title="Robust Loss Mechanism",
        claim_statement="Huber loss bounds outlier gradients.",
        nodes=[
            CausalNode(node_id="huber", label="Huber Loss", role="intervention"),
            CausalNode(node_id="mae", label="Dev MAE", role="outcome"),
        ],
        edges=[CausalEdge(source="huber", target="mae", sign="negative", description="Reduces error")],
        invariants=["Output finite"],
    )
    battery = InterventionCompiler().compile(prog)
    results = [
        InterventionTestResult(test_id=t.test_id, kind=t.kind, passed=True, metric_delta=0.1)
        for t in battery.tests
    ]
    verdict = MechanismAdjudicator().adjudicate(battery, results)
    write_json(root / "mechanism_program.json", prog.to_dict())
    write_json(root / "battery.json", battery.to_dict())
    write_json(root / "intervention_results.json", [r.to_dict() for r in results])
    write_json(root / "mechanism_verdict.json", verdict.to_dict())

    # 4. M12 Proof-Carrying Paper
    doc = PaperDocument(
        paper_id="PAPER-API-1",
        title="Verified Robust Quadratic Study",
        authors=["Popper Agent"],
        sections=[
            PaperSection(
                section_id="sec-abs",
                heading="Abstract",
                kind="abstract",
                prose="Prior work [[cite:alpha2024]] reports gains; our verified dev metric reaches [[metric:m_mae]].",
                metrics=[
                    BoundMetricValue(
                        metric_id="m_mae",
                        label="Dev MAE",
                        value=0.12,
                        unit="mae",
                        claim_id="CLM-A",
                        observation_id="OBS-1",
                        receipt_sha256="c" * 64,
                    )
                ],
                citations=[
                    BoundCitation(
                        cite_key="alpha2024",
                        ft_id=claim_a.ft_id,
                        claim_id="CLM-A",
                        span_sha256=claim_a.span_sha256,
                        verbatim_excerpt=quote_a,
                    )
                ],
            ),
            PaperSection(
                section_id="sec-lim",
                heading="Limitations",
                kind="limitations",
                prose="Results are corroborated only within tested interventions and registered scopes.",
            ),
        ],
        mechanism_verdict=BoundMechanismVerdict.from_verdict(verdict),
    )
    with LiteratureGraphStore(lit_db, readonly=True) as ro_lit:
        compile_res = ProofCarryingPaperCompiler().compile(doc, root / "paper_out", literature_store=ro_lit)
        assert compile_res.ok is True
    return {"lit_db": lit_db, "debate_db": debate_db}


def _get_json(base: str, path: str, token: str | None = None) -> dict:
    headers = {"X-Popper-Token": token} if token else {}
    req = urllib.request.Request(f"{base}{path}", headers=headers)
    with urllib.request.urlopen(req, timeout=10) as resp:
        assert resp.status == 200
        return json.load(resp)


def test_workbench_m8_m12_endpoints_readonly_and_auth(tmp_path):
    project = _init_minimal_project(tmp_path / "project")
    showcase = tmp_path / "showcase"
    seeded = _seed_m8_m12_artifacts(showcase)
    lit_sha_before = file_hash(seeded["lit_db"])
    debate_sha_before = file_hash(seeded["debate_db"])

    server = Workstation(
        ("127.0.0.1", 0),
        project,
        trusted_local=False,
        workbench_artifact_roots=(showcase,),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        token = _get_json(base, "/api/session")["token"]

        # 1. Missing token -> 403 on all 5 routes
        for ep in (
            "/api/v1/workbench/overview",
            "/api/v1/workbench/m8-literature",
            "/api/v1/workbench/m10-swarm",
            "/api/v1/workbench/m11-mechanism",
            "/api/v1/workbench/m12-paper",
        ):
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(f"{base}{ep}", timeout=5)
            assert err.value.code == 403

        # 2. Overview reports all 4 modules available + authority boundary
        ov = _get_json(base, "/api/v1/workbench/overview", token)["data"]
        assert ov["authority_boundary"] == "single_scientific_authority"
        assert ov["holdout_sealed"] is True
        assert ov["available"] == {"literature": True, "swarm": True, "mechanism": True, "paper": True}

        # 3. M8 Literature Graph
        m8 = _get_json(base, "/api/v1/workbench/m8-literature?limit=5", token)["data"]
        assert m8["available"] is True
        assert m8["stats"]["claims_grounded"] == 2
        assert len(m8["contradictions"]) == 1
        assert m8["charter_verification"]["ok"] is True

        # 4. M10 Swarm
        m10 = _get_json(base, "/api/v1/workbench/m10-swarm", token)["data"]
        assert m10["available"] is True
        assert m10["chain_verification"]["ok"] is True
        assert m10["confirmation_unlocked"] is False
        assert len(m10["envelopes"]) == 5
        assert m10["decisions"][0]["payload"]["outcome"] == "approved_for_dev"

        # 5. M11 Mechanism
        m11 = _get_json(base, "/api/v1/workbench/m11-mechanism", token)["data"]
        assert m11["available"] is True
        assert m11["program"]["program_id"] == "PROG-API-1"
        assert m11["verdict"]["mechanism_status"] == "mechanistically_corroborated_within_tested_interventions"

        # 6. M12 Paper
        m12 = _get_json(base, "/api/v1/workbench/m12-paper", token)["data"]
        assert m12["available"] is True
        assert m12["verification"]["ok"] is True
        assert m12["peer_review"]["decision"] == "accept_verified"
        assert "manuscript_tex" in m12 and "\\section" in m12["manuscript_tex"]
        assert "manuscript_md" in m12 and "[[ev:" in m12["manuscript_md"]

        # 7. Strictly read-only: SQLite files byte-for-byte unchanged
        assert file_hash(seeded["lit_db"]) == lit_sha_before
        assert file_hash(seeded["debate_db"]) == debate_sha_before
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_workbench_m8_m12_empty_workspace_graceful_unavailable(tmp_path, monkeypatch):
    monkeypatch.delenv("POPPER_WORKBENCH_SHOWCASE_DIR", raising=False)
    project = _init_minimal_project(tmp_path / "empty_project")
    server = Workstation(("127.0.0.1", 0), project, trusted_local=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        token = _get_json(base, "/api/session")["token"]

        ov = _get_json(base, "/api/v1/workbench/overview", token)["data"]
        assert ov["available"] == {"literature": False, "swarm": False, "mechanism": False, "paper": False}
        assert _get_json(base, "/api/v1/workbench/m8-literature", token)["data"]["available"] is False
        assert _get_json(base, "/api/v1/workbench/m10-swarm", token)["data"]["available"] is False
        assert _get_json(base, "/api/v1/workbench/m11-mechanism", token)["data"]["available"] is False
        assert _get_json(base, "/api/v1/workbench/m12-paper", token)["data"]["available"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_workbench_m8_m12_security_blocklist_and_showcase_env(tmp_path, monkeypatch):
    from popper.services.workbench_m8_m12 import _resolve_contained

    root = tmp_path / "sec_root"
    root.mkdir()
    for forbidden in ("holdout-seal.json", "oracle-private.json", "test.json", "research.sqlite", "holdout.sqlite"):
        (root / forbidden).write_text("secret", encoding="utf-8")
        assert _resolve_contained(root, forbidden) is None
    assert _resolve_contained(root, "../outside.json") is None
    assert _resolve_contained(root, "/etc/passwd") is None

    # Also verify POPPER_WORKBENCH_SHOWCASE_DIR env loading works read-only
    showcase = tmp_path / "env_showcase"
    _seed_m8_m12_artifacts(showcase)
    monkeypatch.setenv("POPPER_WORKBENCH_SHOWCASE_DIR", str(showcase))
    project = _init_minimal_project(tmp_path / "env_project")
    server = Workstation(("127.0.0.1", 0), project, trusted_local=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        token = _get_json(base, "/api/session")["token"]
        ov = _get_json(base, "/api/v1/workbench/overview", token)["data"]
        assert ov["available"] == {"literature": True, "swarm": True, "mechanism": True, "paper": True}
        assert ov["active_root_label"] == "env_showcase"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
