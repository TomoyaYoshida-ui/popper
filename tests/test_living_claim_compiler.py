"""Comprehensive tests for M6-1: Live Evidence Compiler, Gate & Liveness Engine."""
from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from popper.core import ProtocolError, digest, file_hash, initialize, read_json, write_json
from popper.materialize import Materializer
from popper.mcp_server import MCPServer
from popper.research.adaptive_contract import AdaptiveTaskContract
from popper.research.adaptive_protocol import parse_action
from popper.research.adaptive_runtime import AdaptiveResearchRuntime
from popper.research.bound_manuscript import materialize_bound_draft, verify_bound_draft
from popper.research.contracts import Hypothesis
from popper.research.controller import ResearchController
from popper.research.diagnostics import record_failure_diagnostic
from popper.research.evidence_binding import (
    compile_live_evidence,
    compile_live_evidence_from_bundle,
    export_research_evidence,
    render_research_evidence,
)
from popper.research.manuscript_gate import (
    GATE_FAILED,
    PASSED,
    cited_context_ids,
    is_context_id,
    load_known_manuscript_context,
    validate_manuscript_writing,
)
from popper.research.workbench_drafts import compile_live_draft_preview
from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project

_V2_SOURCE = """import argparse, json
p = argparse.ArgumentParser()
for name in ('train', 'input', 'output', 'config', 'seed'):
    p.add_argument('--' + name, required=True)
a = p.parse_args()
rows = json.load(open(a.input))
json.dump([{'id': r['id'], 'prediction': PRED} for r in rows], open(a.output, 'w'))
"""
_V2_BASELINE = _V2_SOURCE.replace("PRED", "0.0")
_V2_CANDIDATE = _V2_SOURCE.replace("PRED", "r['features'][0]")


def _v2_executor(command, workspace, env, stdout, stderr, spec):
    subprocess.run(command, cwd=workspace, env=env, stdout=stdout, stderr=stderr, check=True)


def _make_v2_runtime(root: Path, *, candidate_source: str = _V2_CANDIDATE):
    paths, groups = {}, {}
    for split, offset in [("train", 0), ("dev", 100), ("confirmation", 200)]:
        rows = [
            {"id": str(i), "features": [float(i + 1)], "y": float(i + 1)}
            for i in range(offset, offset + 40)
        ]
        for row in rows:
            groups[row["id"]] = digest([float(row["features"][0])])
        paths[split] = root / f"{split}.json"
        write_json(paths[split], rows)
    contract = AdaptiveTaskContract(
        task_id="living-compiler-v2",
        objective="Predict a continuous target",
        target_column="y",
        feature_names=["x"],
        data_hashes={k: file_hash(p) for k, p in paths.items()},
        baseline={"model": "constant"},
        analysis_unit="independent rows",
        independence_verified=True,
        sampling={"design": "iid_row", "generator_version": "adaptive-tasks/v1"},
        groups=groups,
        bootstrap_seed=123,
        model_seed=17,
        materials=[{"id": "dataset-card", "text": "Continuous predictor"}],
    ).model_dump()
    run_dir = root / "run"
    rt = AdaptiveResearchRuntime(
        run_dir,
        contract,
        paths,
        _V2_BASELINE,
        profile="evidence_driven",
        executor=_v2_executor,
    )
    return root, run_dir, rt


def _v2_problem():
    return parse_action({
        "kind": "propose_problem",
        "question": "Does the measured feature improve MAE?",
        "motivation": "Compare feature predictor vs constant baseline",
        "explanations": ["Feature carries signal", "Feature is noise"],
        "discriminating_intervention": "Predict using feature vs constant",
        "rationale": "Test explanations",
        "evidence_refs": ["dataset-card"],
    })


def _v2_experiment(source: str = _V2_CANDIDATE, config: dict | None = None):
    return parse_action({
        "kind": "run_experiment",
        "mechanism": "Feature carries linear signal",
        "intervention": "Linear feature prediction",
        "config": {} if config is None else config,
        "source_code": source,
        "rationale": "Evaluate predictor on dev",
    })


def _seed_ode_study(root: Path, *, confirm: bool = False, max_steps: int = 1) -> tuple[Path, Path, dict]:
    root.mkdir(parents=True, exist_ok=True)
    project = root / "project"
    run_dir = root / "research"
    copy_registered_project(EXAMPLES / "ode-convergence", project)
    initialize(project)
    ResearchController.initialize(project, run_dir)
    controller = ResearchController(run_dir)
    try:
        controller.run(trusted_local=True, max_steps=max_steps)
        status = controller.confirm(trusted_local=True) if confirm else controller.status()
    finally:
        controller.close()
    return project, run_dir, status


def test_in_progress_live_active_study_and_v2_compatibility(tmp_path):
    # 1. Active v1 study (zero concluded claims)
    project, run_dir, _ = _seed_ode_study(tmp_path / "v1", confirm=False, max_steps=1)

    with pytest.raises(ProtocolError, match="Study"):
        render_research_evidence(project, run_dir, draft_mode="concluded")

    live = compile_live_evidence(project, run_dir, draft_mode="in_progress_live")
    assert live["ok"] is True
    assert live["integrity_ok"] is True
    assert live["integrity_reason"] is None
    assert live["study_status"] == "active"
    assert live["global_liveness"] == "in_progress_dev"
    assert live["concluded_bindings"] == []
    assert len(live["live_bindings"]) >= 1
    for item in live["live_bindings"]:
        assert item["liveness"] == "in_progress_dev"
        assert item["confirmation_ready"] is False
        assert item["trust"] == "dev_exploratory_not_confirmed"
        assert live["liveness_by_id"][item["observation_id"]] == "in_progress_dev"
    assert live["liveness_summary"]["in_progress_dev"] == len(live["live_bindings"])

    rendered_live = render_research_evidence(project, run_dir, draft_mode="in_progress_live")
    assert rendered_live["bundle"]["study_id"] == live["study_id"]
    assert "开发期探索观测" in rendered_live["markdown"]

    # 2. research-runtime/v2 compatibility (no scoring_code_sha256 in research.json)
    v2_proj, v2_run, rt = _make_v2_runtime(tmp_path / "v2")
    try:
        rt.apply(_v2_problem(), "0")
        rt.apply(_v2_experiment(), "1")
        v2_active = compile_live_evidence(v2_proj, v2_run, draft_mode="in_progress_live")
        assert v2_active["ok"] is True
        assert v2_active["integrity_ok"] is True
        assert v2_active["global_liveness"] == "in_progress_dev"
        assert len(v2_active["live_bindings"]) >= 2

        selected = rt.freeze_selection("ready")
        rt.confirm({rt.study_id: digest(selected)})
    finally:
        rt.close()

    v2_concluded = compile_live_evidence(v2_proj, v2_run, draft_mode="in_progress_live")
    assert v2_concluded["ok"] is True
    assert v2_concluded["integrity_ok"] is True
    assert v2_concluded["global_liveness"] == "valid"
    assert len(v2_concluded["concluded_bindings"]) == 1
    binding = v2_concluded["concluded_bindings"][0]
    assert binding["liveness"] == "valid"
    assert binding["confirmation_ready"] is True
    assert v2_concluded["liveness_by_id"][binding["claim_id"]] == "valid"
    assert v2_concluded["liveness_summary"]["valid"] == 1

    # 3. Portable bundle compilation works after workspace deletion
    isolated = tmp_path / "isolated_bundle"
    isolated.mkdir()
    shutil.copy2(v2_run / "research.sqlite", isolated / "research.sqlite")
    manifest = read_json(v2_run / "research.json")
    rev_manifests = {
        p.parent.name: read_json(p)
        for p in sorted((v2_run / "revisions").glob("REV-*/revision.json"))
    }
    shutil.rmtree(v2_proj)

    portable = compile_live_evidence_from_bundle(
        isolated / "research.sqlite", manifest, [], rev_manifests
    )
    assert portable["ok"] is True
    assert portable["integrity_ok"] is True
    assert portable["global_liveness"] == "valid"
    assert portable["concluded_bindings"][0]["claim_id"] == binding["claim_id"]
    assert portable["concluded_bindings"][0]["liveness"] == "valid"


def test_liveness_transitions_stale_invalidated_and_integrity_locked(tmp_path):
    # A. Hypothesis evolution & CodeRevision evolution -> stale_superseded
    v2_proj, v2_run, rt = _make_v2_runtime(tmp_path / "stale")
    try:
        rt.apply(_v2_problem(), "0")
        rt.apply(_v2_experiment(config={"step": 1}), "1")
        obs_first = [o for o in rt.store.list_with_ids("observation") if o["scope"] == "dev"]
        cand_obs = obs_first[-1]
        cand_run = rt.store.get("run", cand_obs["run_id"])
        first_rev_id = cand_run["revision_id"]
        first_design = rt.store.get("design", cand_run["design_id"])
        cand_hid = first_design["hypothesis_id"]

        # Record a child hypothesis via evolved_to lineage sidecar + newer revision via mutated_to
        alt_hid = "H-" + digest({"child_of": cand_hid})[:24]
        rt.store.add_hypothesis(
            Hypothesis(
                alt_hid,
                rt.study_id,
                1,
                None,
                "Evolved mechanism",
                "frozen regression task",
                ("relative MAE improvement >5%",),
                ("interval refutes",),
                ("equivalence",),
            )
        )
        rt.store.lineage.add_edge(
            study_id=rt.study_id,
            source_kind="hypothesis",
            source_id=cand_hid,
            relation="evolved_to",
            target_kind="hypothesis",
            target_id=alt_hid,
        )
        rt.store.lineage.add_edge(
            study_id=rt.study_id,
            source_kind="code_revision",
            source_id=first_rev_id,
            relation="mutated_to",
            target_kind="code_revision",
            target_id="REV-child000000000000000000",
        )
    finally:
        rt.close()

    stale_live = compile_live_evidence(v2_proj, v2_run, draft_mode="in_progress_live")
    assert stale_live["integrity_ok"] is True
    assert stale_live["liveness_by_id"][cand_obs["entity_id"]] == "stale_superseded"
    assert stale_live["liveness_by_id"][cand_hid] == "stale_superseded"
    assert stale_live["liveness_summary"]["stale_superseded"] >= 1

    # B. Dirty source_control.source_files_clean === False -> stale_superseded
    dirty_proj, dirty_run, _ = _seed_ode_study(tmp_path / "dirty", confirm=False, max_steps=1)
    dirty_manifest = read_json(dirty_run / "research.json")
    dirty_revs = {}
    for rp in sorted((dirty_run / "revisions").glob("REV-*/revision.json")):
        rd = read_json(rp)
        # Keep the same revision_id in dict for bundle test with modified source_files_clean=False?
        # Instead recompute identity hash when dirty in a fresh bundle or use git dirty flag
        dirty_revs[rp.parent.name] = rd
    # Verify via bundle with a synthetic dirty source_control matching the run's revision_id
    first_rev_key = next(iter(dirty_revs))
    dirty_rev_doc = dict(dirty_revs[first_rev_key])
    dirty_identity = dict(dirty_rev_doc["identity"])
    dirty_identity["source_control"] = {
        "kind": "git",
        "head_commit": "a" * 40,
        "project_path": ".",
        "source_files_clean": False,
        "source_status_sha256": "b" * 64,
    }
    # Check both: dirty source_files_clean via git repo or via _compile_from_snapshot_data / unrun rev
    new_rev_id = "REV-" + digest(dirty_identity)[:24]
    new_rev_dir = dirty_run / "revisions" / new_rev_id
    shutil.copytree(dirty_run / "revisions" / first_rev_key, new_rev_dir)
    write_json(
        new_rev_dir / "revision.json",
        {**dirty_rev_doc, "revision_id": new_rev_id, "identity": dirty_identity},
    )
    dirty_live = compile_live_evidence(dirty_proj, dirty_run, draft_mode="in_progress_live")
    assert dirty_live["integrity_ok"] is True
    assert any(v == "stale_superseded" for v in dirty_live["liveness_by_id"].values())

    # Also test direct dirty source_files_clean === False on a run's own revision (real git dirty tree)
    git_proj = tmp_path / "git_dirty" / "project"
    git_run = tmp_path / "git_dirty" / "research"
    git_proj.parent.mkdir(parents=True, exist_ok=True)
    copy_registered_project(EXAMPLES / "ode-convergence", git_proj)
    subprocess.run(["git", "init"], cwd=git_proj, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=git_proj, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=git_proj, capture_output=True, check=True)
    subprocess.run(["git", "add", "."], cwd=git_proj, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=git_proj, capture_output=True, check=True)
    # Make model.py dirty (uncommitted modification) before initialize/run
    (git_proj / "model.py").write_text(
        (git_proj / "model.py").read_text(encoding="utf-8") + "\n# dirty\n",
        encoding="utf-8",
    )
    initialize(git_proj)
    ResearchController.initialize(git_proj, git_run)
    gc = ResearchController(git_run)
    try:
        gc.run(trusted_local=True, max_steps=1)
    finally:
        gc.close()
    git_dirty_live = compile_live_evidence(git_proj, git_run, draft_mode="in_progress_live")
    assert git_dirty_live["integrity_ok"] is True
    assert any(b["liveness"] == "stale_superseded" for b in git_dirty_live["live_bindings"])

    # C. Refuted judgment -> invalidated_refuted
    ref_proj, ref_run, ref_rt = _make_v2_runtime(tmp_path / "refuted")
    try:
        ref_rt.apply(_v2_problem(), "0")
        # Candidate predicts wrong sign (negative feature), gets refuted on dev
        bad_src = _V2_SOURCE.replace("PRED", "-10.0 * r['features'][0]")
        ref_rt.apply(_v2_experiment(source=bad_src), "1")
        ref_obs = [o for o in ref_rt.store.list_with_ids("observation") if o["scope"] == "dev"][-1]
    finally:
        ref_rt.close()
    ref_live = compile_live_evidence(ref_proj, ref_run, draft_mode="in_progress_live")
    assert ref_live["liveness_by_id"][ref_obs["entity_id"]] == "invalidated_refuted"

    # D. Integrity locked: dataset input_hashes mismatch, CodeRevision tamper, and SQLite tamper
    # D1. Input hash mismatch
    tamper_ds_proj, tamper_ds_run, _ = _seed_ode_study(tmp_path / "tamper_ds", confirm=True, max_steps=2)
    (tamper_ds_proj / "dev.json").write_text("[]", encoding="utf-8")
    locked_ds = compile_live_evidence(tamper_ds_proj, tamper_ds_run, draft_mode="in_progress_live")
    assert locked_ds["ok"] is False
    assert locked_ds["integrity_ok"] is False
    assert locked_ds["global_liveness"] == "integrity_locked"
    assert locked_ds["liveness_by_id"]["__global__"] == "integrity_locked"
    assert all(
        b["liveness"] == "integrity_locked"
        for b in locked_ds["concluded_bindings"] + locked_ds["live_bindings"]
    )

    # D2. CodeRevision file corruption
    tamper_rev_proj, tamper_rev_run, _ = _seed_ode_study(tmp_path / "tamper_rev", confirm=False, max_steps=1)
    code_file = next((tamper_rev_run / "revisions").glob("REV-*/code/*.py"))
    code_file.write_text("# corrupted\n", encoding="utf-8")
    locked_rev = compile_live_evidence(tamper_rev_proj, tamper_rev_run, draft_mode="in_progress_live")
    assert locked_rev["integrity_ok"] is False
    assert locked_rev["global_liveness"] == "integrity_locked"

    # D3. SQLite tampering (store.verify fails)
    tamper_db_proj, tamper_db_run, _ = _seed_ode_study(tmp_path / "tamper_db", confirm=False, max_steps=1)
    conn = sqlite3.connect(tamper_db_run / "research.sqlite")
    conn.execute("UPDATE events SET hash = '0000' WHERE seq = 1")
    conn.commit()
    conn.close()
    locked_db = compile_live_evidence(tamper_db_proj, tamper_db_run, draft_mode="in_progress_live")
    assert locked_db["integrity_ok"] is False
    assert locked_db["global_liveness"] == "integrity_locked"


def test_manuscript_gate_clm_ids_numeric_consistency_diag_and_liveness():
    claim_id = "clm_" + "a" * 26
    obs_id = "OBS-known1"
    diag_id = "DIAG-0123456789abcdef"
    lit_id = "LIT-abc1"
    known = (claim_id, obs_id, diag_id, lit_id)

    # 1. clm_* is recognized as context ID, while [[claim:C001]] is NOT
    assert is_context_id(claim_id) is True
    assert is_context_id("C001") is False
    assert claim_id in cited_context_ids(f"效应 [[claim:{claim_id}]]0.18[[/claim]]。")

    no_ctx = validate_manuscript_writing("准确率为 [[claim:C001]]95.3%[[/claim]]。", known_ids=known)
    assert no_ctx["passed"] is False
    assert any(p["type"] == "缺上下文引用" for p in no_ctx["problems"])

    auth = {
        obs_id: {"kind": "observation", "values": [0.953], "unit": "ratio", "scope": "confirmation"},
        claim_id: {
            "kind": "claim",
            "values": [0.18, 0.10, 0.26, 0.5],
            "unit": "mae",
            "metric": "mae",
            "effect_type": "relative_mae_improvement",
            "scientific_status": "supported",
        },
    }
    liveness = {obs_id: "valid", claim_id: "valid", diag_id: "in_progress_dev"}

    # 2. Valid matching numbers (% -> /100 for ratio, CI95, year 2026, 95% CI label)
    good_text = (
        f"2026 年研究中，确认准确率为 [[claim:C1]]95.3%[[/claim]]（[[ev:{obs_id}]]，[[ref:{lit_id}]]）。\n"
        f"MAE 改善 [[claim:{claim_id}]]0.18[[/claim]]，95% CI [0.10, 0.26]，残差归因见 [[ref:{diag_id}]]。"
    )
    ok_res = validate_manuscript_writing(
        good_text, known_ids=known, authoritative_values=auth, liveness_by_id=liveness
    )
    assert ok_res["passed"] is True
    assert ok_res["status"] == PASSED

    # 3. Mismatched / forged numbers with valid OBS-* or clm_* fail numeric consistency
    forged_obs = validate_manuscript_writing(
        f"确认准确率为 [[claim:C1]]99.9%[[/claim]]（[[ev:{obs_id}]]）。",
        known_ids=known,
        authoritative_values=auth,
        liveness_by_id=liveness,
    )
    assert forged_obs["passed"] is False
    assert any(p["type"] == "数值与证据不一致" for p in forged_obs["problems"])

    forged_p = validate_manuscript_writing(
        f"MAE 改善 [[claim:{claim_id}]]0.18[[/claim]]，p < 0.05。",
        known_ids=known,
        authoritative_values=auth,
        liveness_by_id=liveness,
    )
    assert forged_p["passed"] is False
    assert any(p["type"] == "数值与证据不一致" for p in forged_p["problems"])

    # 4. DIAG-* standalone numeric claim fails with 诊断不可替代观察; qualitative DIAG-* passes
    diag_num = validate_manuscript_writing(
        f"新方法准确率达到 [[claim:C1]]95.3%[[/claim]]（[[ev:{diag_id}]]）。",
        known_ids=known,
        authoritative_values=auth,
        liveness_by_id=liveness,
    )
    assert diag_num["passed"] is False
    assert any(p["type"] == "诊断不可替代观察" for p in diag_num["problems"])

    diag_qual = validate_manuscript_writing(
        f"误差归因（[[ref:{diag_id}]]）显示高步长区域残差偏大。",
        known_ids=known,
        authoritative_values=auth,
        liveness_by_id=liveness,
    )
    assert diag_qual["passed"] is True

    # 5. Invalidated & integrity_locked & stale_superseded liveness checks
    invalid_res = validate_manuscript_writing(
        f"MAE 改善 [[claim:{claim_id}]]0.18[[/claim]]。",
        known_ids=known,
        authoritative_values=auth,
        liveness_by_id={**liveness, claim_id: "invalidated_refuted"},
    )
    assert invalid_res["passed"] is False
    assert any(p["type"] == "引用已失效" for p in invalid_res["problems"])

    locked_res = validate_manuscript_writing(
        f"误差归因见 [[ref:{diag_id}]]。",
        known_ids=known,
        authoritative_values=auth,
        liveness_by_id={"__global__": "integrity_locked"},
    )
    assert locked_res["passed"] is False
    assert any(p["type"] == "完整性锁定" for p in locked_res["problems"])

    stale_res = validate_manuscript_writing(
        f"MAE 改善 [[claim:{claim_id}]]0.18[[/claim]]。",
        known_ids=known,
        authoritative_values=auth,
        liveness_by_id={**liveness, claim_id: "stale_superseded"},
    )
    assert stale_res["passed"] is True
    assert len(stale_res["stale_warnings"]) == 1
    assert stale_res["stale_warnings"][0]["type"] == "声明已过时"


def test_compile_live_draft_preview_mcp_and_materializer_end_to_end(tmp_path):
    v2_proj, v2_run, rt = _make_v2_runtime(tmp_path / "e2e")
    try:
        rt.apply(_v2_problem(), "0")
        rt.apply(_v2_experiment(), "1")
        selected = rt.freeze_selection("done")
        rt.confirm({rt.study_id: digest(selected)})
        claim_row = rt.store.list_with_ids("claim")[0]
        claim_id = claim_row["entity_id"]
        obs_id = claim_row["observation_refs"][1]
        obs_val = rt.store.get("observation", obs_id)["value"]
        study_id = rt.study_id
    finally:
        rt.close()

    diag = record_failure_diagnostic(
        run_dir=v2_run,
        study_id=study_id,
        run_id="RUN-diag-e2e",
        design_id="D-e2e",
        hypothesis_id=claim_row["hypothesis_id"],
        evaluator_id="vector-mae-v1",
        error_type="SliceAttributionNote",
        stage="diagnostics",
        reason="Tail residuals on large x",
    )
    diag_id = diag["diag_id"]

    # Stateless compile_live_draft_preview makes zero disk writes
    before_files = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    good_preview = compile_live_draft_preview(
        v2_proj,
        v2_run,
        {
            "title": "Valid Live Preview",
            "sections": [
                {
                    "heading": "Results",
                    "body": (
                        f"2026 年验证：候选 MAE 为 [[claim:{claim_id}]]{obs_val:.6g}[[/claim]]"
                        f"（[[ev:{obs_id}]]，归因参考 [[ref:{diag_id}]]）。"
                    ),
                }
            ],
        },
    )
    after_files = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert before_files == after_files
    assert good_preview["ok"] is True
    assert good_preview["status"] == PASSED
    assert good_preview["global_liveness"] == "valid"
    assert len(good_preview["cited_details"]) >= 2

    bad_num_preview = compile_live_draft_preview(
        v2_proj,
        v2_run,
        f"候选 MAE 为 [[claim:{claim_id}]]9999.0[[/claim]]（[[ev:{obs_id}]]）。",
    )
    assert bad_num_preview["ok"] is False
    assert bad_num_preview["status"] == GATE_FAILED

    bad_diag_preview = compile_live_draft_preview(
        v2_proj,
        v2_run,
        f"候选 MAE 为 [[claim:C1]]0.0[[/claim]]（[[ev:{diag_id}]]）。",
    )
    assert bad_diag_preview["ok"] is False
    assert bad_diag_preview["status"] == GATE_FAILED

    # MCP popper_check_manuscript enforces numeric consistency
    server = MCPServer([tmp_path], default_project=v2_proj, default_run_dir=v2_run)
    mcp_ok = server._call_tool(
        "popper_check_manuscript",
        {"text": f"候选 MAE 为 [[claim:{claim_id}]]{obs_val:.6g}[[/claim]]（[[ev:{obs_id}]]）。"},
    )
    assert mcp_ok["passed"] is True

    mcp_bad = server._call_tool(
        "popper_check_manuscript",
        {"text": f"候选 MAE 为 [[claim:{claim_id}]]888.88[[/claim]]（[[ev:{obs_id}]]）。"},
    )
    assert mcp_bad["passed"] is False
    assert any(p["type"] == "数值与证据不一致" for p in mcp_bad["problems"])

    # Materializer passes authoritative_values & liveness_by_id
    ctx = load_known_manuscript_context(v2_proj, run_dirs=(v2_run,))
    out_dir = tmp_path / "mat_out"
    mat_ok = Materializer(v2_proj).materialize(
        {
            "title": "Valid Mat",
            "sections": [
                {
                    "heading": "Res",
                    "body": f"MAE [[claim:{claim_id}]]{obs_val:.6g}[[/claim]]（[[ev:{obs_id}]]）。",
                }
            ],
        },
        out_dir,
        known_ids=ctx["known_ids"],
        authoritative_values=ctx["authoritative_values"],
        liveness_by_id=ctx["liveness_by_id"],
    )
    assert mat_ok["status"] == "materialized"

    with pytest.raises(ProtocolError, match="数值与证据不一致"):
        Materializer(v2_proj).materialize(
            {
                "title": "Bad Mat",
                "sections": [
                    {
                        "heading": "Res",
                        "body": f"MAE [[claim:{claim_id}]]777.0[[/claim]]（[[ev:{obs_id}]]）。",
                    }
                ],
            },
            tmp_path / "mat_bad",
            known_ids=ctx["known_ids"],
            authoritative_values=ctx["authoritative_values"],
            liveness_by_id=ctx["liveness_by_id"],
        )

    # Tamper input file -> compile_live_draft_preview must refuse passed with integrity_locked
    (v2_proj / "dev.json").write_text("[]", encoding="utf-8")
    locked_preview = compile_live_draft_preview(
        v2_proj,
        v2_run,
        f"误差归因见 [[ref:{diag_id}]]。",
    )
    assert locked_preview["ok"] is False
    assert locked_preview["status"] == "integrity_locked"


def test_bound_manuscript_allows_concluded_negative_claims_and_blocks_integrity_locked(tmp_path):
    # Seed a concluded study where candidate passes dev but fails confirmation -> not_supported_in_scope
    project = tmp_path / "neg_proj"
    run_dir = tmp_path / "neg_run"
    copy_registered_project(EXAMPLES / "ode-convergence", project)
    model_py = project / "model.py"
    src = model_py.read_text(encoding="utf-8")
    src = src.replace(
        '    scheme = load(args.config)["scheme"]',
        '    scheme = load(args.config)["scheme"]\n'
        '    rows_peek = load(args.instance)\n'
        '    if scheme == "midpoint" and rows_peek and str(rows_peek[0].get("id", "")).startswith("test"):\n'
        '        scheme = "euler"',
    )
    model_py.write_text(src, encoding="utf-8")
    initialize(project)
    ResearchController.initialize(project, run_dir)
    controller = ResearchController(run_dir)
    try:
        controller.run(trusted_local=True, max_steps=2)
        final = controller.confirm(trusted_local=True)
        assert final["claims"][0]["status"] == "not_supported_in_scope"
        claim_id = final["claims"][0]["claim_id"]
    finally:
        controller.close()

    evidence_dir = tmp_path / "neg_evidence"
    export_research_evidence(project, run_dir, evidence_dir)
    draft_spec = tmp_path / "neg_draft_spec.json"
    write_json(
        draft_spec,
        {
            "schema_version": "1.0",
            "title": "Negative Claim Draft",
            "sections": [
                {
                    "heading": "Results",
                    "blocks": [
                        {"kind": "claim", "claim_id": claim_id},
                        {"kind": "author_note", "text": "Negative finding documented truthfully."},
                    ],
                }
            ],
        },
    )
    draft_dir = tmp_path / "neg_draft_out"
    mat = materialize_bound_draft(project, run_dir, evidence_dir, draft_spec, draft_dir)
    assert mat["status"] == "draft_needs_review"
    assert verify_bound_draft(project, run_dir, evidence_dir, draft_spec, draft_dir)["ok"] is True
    manuscript_md = (draft_dir / "manuscript.md").read_text(encoding="utf-8")
    assert "未达到最小有意义效应" in manuscript_md or "证据不足" in manuscript_md

    # Verify integrity_locked blocks bound_manuscript verification/materialization
    (project / "dev.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ProtocolError):
        verify_bound_draft(project, run_dir, evidence_dir, draft_spec, draft_dir)


def test_manuscript_gate_smuggling_unicode_minus_years_and_qualitative_liveness():
    claim_id = "clm_" + "b" * 26
    obs_id = "OBS-num-1"
    lit_id = "LIT-ref-1"
    known = (claim_id, obs_id, lit_id)
    auth = {
        obs_id: {"kind": "observation", "values": [0.42], "unit": "mae", "scope": "confirmation"},
        claim_id: {
            "kind": "claim",
            "values": [0.42],
            "unit": "mae",
            "metric": "mae",
            "effect_type": "absolute_metric_difference",
            "scientific_status": "supported",
        },
    }
    liveness = {obs_id: "valid", claim_id: "valid"}

    # 1. Cross-sentence numeric smuggling (bare prose, C001, LIT-only) rejected
    for forged_seg1 in (
        "Accuracy improved to 99.9%.",
        "[[claim:C001]]Accuracy improved to 99.9%[[/claim]].",
        f"Accuracy improved to 99.9% [[ref:{lit_id}]].",
    ):
        smuggled = validate_manuscript_writing(
            f"{forged_seg1} Valid bound result [[claim:{claim_id}]]0.42[[/claim]] ([[ev:{obs_id}]]).",
            known_ids=known,
            authoritative_values=auth,
            liveness_by_id=liveness,
        )
        assert smuggled["passed"] is False
        assert smuggled["status"] == GATE_FAILED
        assert any(p["type"] == "数值与证据不一致" for p in smuggled["problems"])

    # 2. Unicode minus U+2212 sign flip rejected (+0.42 != -0.42)
    uminus = validate_manuscript_writing(
        f"MAE delta was [[claim:{claim_id}]]\u22120.42[[/claim]] ([[ev:{obs_id}]]).",
        known_ids=known,
        authoritative_values=auth,
        liveness_by_id=liveness,
    )
    assert uminus["passed"] is False
    assert any(p["type"] == "数值与证据不一致" for p in uminus["problems"])

    # 3. 2025% and MAE = 2000 rejected, while (Smith, 2024), 2024年, and 2024-05-01 mask cleanly
    for bad_num in (
        f"Accuracy improved by [[claim:{claim_id}]]2025%[[/claim]] ([[ev:{obs_id}]]).",
        f"MAE = [[claim:{claim_id}]]2000[[/claim]] ([[ev:{obs_id}]]).",
    ):
        bad_res = validate_manuscript_writing(
            bad_num, known_ids=known, authoritative_values=auth, liveness_by_id=liveness
        )
        assert bad_res["passed"] is False
        assert any(p["type"] == "数值与证据不一致" for p in bad_res["problems"])

    good_year_res = validate_manuscript_writing(
        f"As noted in (Smith, 2024) and 2024年 (updated 2024-05-01), MAE = [[claim:{claim_id}]]0.42[[/claim]] ([[ev:{obs_id}]]).",
        known_ids=known,
        authoritative_values=auth,
        liveness_by_id=liveness,
    )
    assert good_year_res["passed"] is True

    # 4. Qualitative positive claims citing invalidated entities rejected, truthful negative allowed
    inv_liveness = {obs_id: "invalidated_refuted", claim_id: "invalidated_refuted"}
    for pos_qual in (
        f"Our method significantly outperformed the baseline ([[claim:{claim_id}]]).",
        f"该方法显著优于基线模型（{claim_id}）。",
    ):
        q_bad = validate_manuscript_writing(
            pos_qual, known_ids=known, authoritative_values=auth, liveness_by_id=inv_liveness
        )
        assert q_bad["passed"] is False
        assert any(p["type"] == "引用已失效" for p in q_bad["problems"])

    neg_qual = validate_manuscript_writing(
        f"The candidate was refuted and did not outperform the baseline ({claim_id}).",
        known_ids=known,
        authoritative_values=auth,
        liveness_by_id=inv_liveness,
    )
    assert neg_qual["passed"] is True

    confirm_obs_id = "OBS-confirm-882722bb0536f15e5d"
    neutral_obs = validate_manuscript_writing(
        f"Verified observation {confirm_obs_id}.",
        known_ids=(confirm_obs_id,),
        authoritative_values={confirm_obs_id: {"kind": "observation", "values": [1.0], "unit": "mae"}},
        liveness_by_id={confirm_obs_id: "invalidated_inconclusive"},
    )
    assert neutral_obs["passed"] is True
