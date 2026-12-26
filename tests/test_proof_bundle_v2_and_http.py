"""M6-2 tests: Readout drilldown, EventsService fingerprints, Proof Bundle v2, and HTTP routes."""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

from popper.cli import main as cli_main
from popper.core import ProtocolError, canonical, digest, file_hash, initialize, read_json, write_json
from popper.research.controller import ResearchController
from popper.research.diagnostics import generate_and_store_diagnostics
from popper.research.intake import intake
from popper.research.proof_bundle import (
    BUNDLE_SCHEMA_VERSION,
    BUNDLE_SCHEMA_VERSION_V2,
    VERIFICATION_LEVEL,
    VERIFICATION_LEVEL_V2,
    compile_proof_bundle,
    verify_proof_bundle,
)
from popper.research.readout import read_research_state
from popper.research.revisions import CodeEdit, RevisionStore
from popper.research.store import ResearchStore
from popper.server import Workstation
from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project


def _seed_ode_study(root: Path, *, run: bool = True, confirm: bool = True, with_extra_rev: bool = False):
    project = root / "project"
    run_dir = root / "research"
    copy_registered_project(EXAMPLES / "ode-convergence", project)
    raw_csv = project / "observations.csv"
    raw_csv.write_text(
        "step_size,order_est,label\n"
        "0.1,1.0,0\n0.05,2.0,1\n0.025,4.0,1\n0.0125,4.0,1\n"
        "0.2,1.0,0\n0.15,2.0,1\n0.08,4.0,1\n0.04,4.0,1\n"
        "0.3,1.0,0\n0.25,2.0,1\n",
        encoding="utf-8",
    )
    intake(
        project,
        raw="observations.csv",
        split_strategy="random",
        seed=7,
        source_note="m6-ode-fixture",
        target_column="label",
        train_ratio="0.600000",
        dev_ratio="0.200000",
        holdout_ratio="0.200000",
    )
    initialize(project)
    ResearchController.initialize(project, run_dir)
    controller = ResearchController(run_dir)
    final = None
    extra_rev = None
    try:
        if run:
            controller.run(trusted_local=True, max_steps=2)
        if with_extra_rev:
            extra_rev = _create_extra_revision(run_dir, project)
        if confirm:
            final = controller.confirm(trusted_local=True)
    finally:
        controller.close()
    if with_extra_rev:
        return project, run_dir, final, extra_rev
    return project, run_dir, final


def _mutate_zip(src_zip: Path, dst_zip: Path, mutator) -> None:
    entries: dict[str, bytes] = {}
    with zipfile.ZipFile(src_zip, "r") as zf:
        for info in zf.infolist():
            entries[info.filename] = zf.read(info.filename)
    mutator(entries)
    with zipfile.ZipFile(dst_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _create_extra_revision(run_dir: Path, project: Path, parent_rev_id: str | None = None) -> str:
    rev_store = RevisionStore(run_dir / "revisions")
    code_path = project / "model.py"
    original = code_path.read_text(encoding="utf-8")
    store = ResearchStore(run_dir / "research.sqlite", readonly=True)
    try:
        designs = store.list_with_ids("design")
        target_design = designs[-1]
        hid = target_design["hypothesis_id"]
        did = target_design["entity_id"]
    finally:
        store.close()
    rev = rev_store.create(
        project,
        hid,
        did,
        [CodeEdit(
            path="model.py",
            replacement=original + "\n# extra lineage rev\n",
            original_sha256=file_hash(code_path),
        )],
        "agent",
        parent_revision_id=parent_rev_id,
    )
    return rev["revision_id"]


def _seed_sidecars_and_diag(project: Path, run_dir: Path, study_id: str, extra_rev_id: str) -> str:
    store = ResearchStore(run_dir / "research.sqlite")
    try:
        runs = [r for r in store.list_with_ids("run") if r.get("study_id") == study_id]
        dev_run = next((r for r in runs if not r["entity_id"].startswith("RUN-confirm-")), runs[0])
        diag_id = "DIAG-" + digest({"study": study_id, "run": dev_run["entity_id"]})[:16]
        diag_dir = run_dir / "diagnostics"
        diag_dir.mkdir(parents=True, exist_ok=True)
        diag_payload = {
            "schema": "research-diagnostics/v1",
            "diag_id": diag_id,
            "trust": "unverified_diagnostic_attribution",
            "study_id": study_id,
            "run_id": dev_run["entity_id"],
            "design_id": dev_run["design_id"],
            "hypothesis_id": "H-cand-1",
            "hypothesis_version": 1,
            "source_split": "dev",
            "n_rows": 4,
            "metric": {"name": "order_error", "direction": "min"},
            "residual_quantiles": {"min": 0.0, "p50": 0.05, "p90": 0.1, "max": 0.15},
            "worst_subgroups": [],
            "slice_comparison": [],
            "feature_error_signals": [],
            "execution_failure_mode": None,
        }
        diag_path = diag_dir / f"{diag_id}.json"
        write_json(diag_path, diag_payload)
        store.diagnostic_sidecars.upsert(
            diag_id=diag_id,
            study_id=study_id,
            run_id=dev_run["entity_id"],
            design_id=dev_run["design_id"],
            hypothesis_id="H-cand-1",
            hypothesis_version=1,
            source_split="dev",
            artifact_sha256=file_hash(diag_path),
            summary={"note": "diag drilldown test"},
        )
        store.lineage.add_edge(
            study_id=study_id,
            source_kind="code_revision",
            source_id=extra_rev_id,
            relation="mutated_to",
            target_kind="diagnostic",
            target_id=diag_id,
        )
        store.failure_modes.record(
            study_id=study_id,
            hypothesis_id="H-cand-1",
            hypothesis_version=1,
            design_id=dev_run["design_id"],
            revision_id=extra_rev_id,
            source_split="dev",
            failure_kind="rejected_evolution",
            pattern={"reason": "dead end branch"},
            diagnostic_refs=[diag_id],
        )
        return diag_id
    finally:
        store.close()


def _seed_lit_scoop_fulltext(project: Path, run_dir: Path) -> None:
    lit_dir = run_dir / "literature"
    lit_dir.mkdir(parents=True, exist_ok=True)
    write_json(
        lit_dir / "search-1.json",
        {
            "papers": [
                {
                    "title": "Runge-Kutta Convergence Guarantees",
                    "source": "arxiv",
                    "doi": "10.1234/rk.2024",
                    "abstract": "Fourth-order Runge-Kutta convergence analysis.",
                }
            ]
        },
    )
    scoop_dir = run_dir / "scoop"
    scoop_dir.mkdir(parents=True, exist_ok=True)
    paper = {
        "paper_id": "p1",
        "title": "Adaptive ODE Step Size Bounds",
        "source": "semantic_scholar",
        "arxiv_id": "2401.00001",
        "abstract": "Step size bounds for ODE solvers.",
    }
    write_json(scoop_dir / "step2.json", {"papers": [paper]})
    write_json(scoop_dir / "step4.json", {"candidate_paper_ids": ["p1"]})
    ft_file = scoop_dir / "papers" / "p1.txt"
    ft_file.parent.mkdir(parents=True, exist_ok=True)
    ft_text = "Fulltext passage showing adaptive ODE step size error scales strictly as O(h^4) across dev steps."
    ft_file.write_text(ft_text, encoding="utf-8")
    write_json(
        scoop_dir / "step5.json",
        {
            "papers": [
                {
                    "paper_id": "p1",
                    "access": "fulltext",
                    "closest_passage": ft_text,
                    "artifacts": {"text": "papers/p1.txt", "text_sha256": file_hash(ft_file)},
                }
            ]
        },
    )
    write_json(scoop_dir / "step7.json", {"status": "completed"})


def test_readout_drilldown_diagnostics_evidence_sources_and_receipt_integrity(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    project, run_dir, final, extra_rev = _seed_ode_study(ws, run=True, confirm=True, with_extra_rev=True)
    study_id = read_json(run_dir / "research.json")["study_id"]
    diag_id = _seed_sidecars_and_diag(project, run_dir, study_id, extra_rev)
    _seed_lit_scoop_fulltext(project, run_dir)

    db_before = file_hash(run_dir / "research.sqlite")
    state = read_research_state(run_dir)
    assert state["ok"] is True
    assert file_hash(run_dir / "research.sqlite") == db_before

    # 1. Diagnostics merged with sidecar metadata (controller may already emit dev DIAG-*)
    diag_by_id = {d["diag_id"]: d for d in state["diagnostics"]}
    assert diag_id in diag_by_id
    d0 = diag_by_id[diag_id]
    assert d0["residual_quantiles"]["p90"] == 0.1
    assert d0["created_seq"] is not None
    assert d0["artifact_sha256"]

    # 2. Evidence sources: literature, scoop, fulltext, observations
    ev_src = state["evidence_sources"]
    assert len(ev_src["literature"]) == 1
    assert ev_src["literature"][0]["id"].startswith("LIT-")
    assert len(ev_src["scoop"]) == 1
    assert ev_src["scoop"][0]["id"].startswith("SCOOP-")
    assert len(ev_src["fulltext"]) == 1
    assert ev_src["fulltext"][0]["id"].startswith("FT-")

    obs_map = ev_src["observations"]
    assert len(obs_map) >= 2
    for obs_id, item in obs_map.items():
        assert obs_id.startswith("OBS-")
        assert item["receipt_integrity_ok"] is True
        preview = item["receipt_preview"]
        assert set(preview) == {"metric", "per_seed", "ci95", "slices", "selected_value"}
        serialized = json.dumps(preview)
        assert "holdout_rows" not in serialized
        assert "holdout_labels" not in serialized

    # 3. Live compiler projection present and non-crashing
    assert isinstance(state["live_compiler"], dict)
    assert state["live_compiler"]["study_id"] == study_id

    # 4. Fault injection on observation artifacts -> receipt_integrity_ok=False without crash
    store = ResearchStore(run_dir / "research.sqlite")
    try:
        obs_rows = store.list_with_ids("observation")
        target_obs = obs_rows[0]
        art_path = Path(target_obs["artifact_id"])
        # Tamper artifact content (hash mismatch)
        orig_bytes = art_path.read_bytes()
        art_path.write_text(
            json.dumps({**read_json(art_path), "holdout_rows": [{"id": "x"}]}),
            encoding="utf-8",
        )
        tampered_state = read_research_state(run_dir)
        assert tampered_state["ok"] is True
        tampered_entry = tampered_state["evidence_sources"]["observations"][target_obs["entity_id"]]
        assert tampered_entry["receipt_integrity_ok"] is False
        assert tampered_entry["receipt_preview"] is None

        # Restore valid artifact, then test symlink if OS allows
        art_path.write_bytes(orig_bytes)
        outside_file = tmp_path / "outside.json"
        outside_file.write_bytes(orig_bytes)
        # Point another observation to a forbidden filename or missing file
        store._unsafe_conn.execute(
            "UPDATE snapshots SET payload = json_set(payload, '$.artifact_id', ?) WHERE kind='observation' AND entity_id=?",
            (str(project / "test.json"), target_obs["entity_id"]),
        )
        store._unsafe_conn.commit()
    finally:
        store.close()

    forbidden_state = read_research_state(run_dir)
    assert forbidden_state["ok"] is True
    assert forbidden_state["evidence_sources"]["observations"][target_obs["entity_id"]]["receipt_integrity_ok"] is False
    assert forbidden_state["evidence_sources"]["observations"][target_obs["entity_id"]]["receipt_preview"] is None


def test_events_service_fingerprints_detects_diag_rev_inputs_and_worktree(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    project, run_dir, _ = _seed_ode_study(ws, run=True, confirm=False)
    study_id = read_json(run_dir / "research.json")["study_id"]

    server = Workstation(("127.0.0.1", 0), project, research_runs=[run_dir], trusted_local=False)
    try:
        events_svc = server._service("events")
        fp0 = events_svc._fingerprints()["research"]

        # 1. Adding diagnostics file changes fingerprint
        extra_rev = _create_extra_revision(run_dir, project)
        fp1 = events_svc._fingerprints()["research"]
        assert fp1 != fp0

        _seed_sidecars_and_diag(project, run_dir, study_id, extra_rev)
        fp2 = events_svc._fingerprints()["research"]
        assert fp2 != fp1

        # 2. Modifying an input_hashes file on disk changes fingerprint
        model_file = project / "model.py"
        model_file.write_text(model_file.read_text(encoding="utf-8") + "\n# disk edit\n", encoding="utf-8")
        fp3 = events_svc._fingerprints()["research"]
        assert fp3 != fp2

        # 3. Updating revision-worktrees.sqlite changes fingerprint
        wt_db = run_dir / "revision-worktrees.sqlite"
        wt_db.write_text("worktree-change", encoding="utf-8")
        fp4 = events_svc._fingerprints()["research"]
        assert fp4 != fp3
    finally:
        server.server_close()


@pytest.mark.parametrize("fmt", ["zip", "dir"])
def test_proof_bundle_v2_compile_and_portable_verify_after_workspace_delete(tmp_path, fmt):
    ws = tmp_path / "author_ws"
    ws.mkdir()
    project, run_dir, final, extra_rev = _seed_ode_study(ws, run=True, confirm=True, with_extra_rev=True)
    study_id = read_json(run_dir / "research.json")["study_id"]
    diag_id = _seed_sidecars_and_diag(project, run_dir, study_id, extra_rev)

    state_before = read_research_state(run_dir)
    expected_diag_count = len(state_before["diagnostics"])
    expected_edge_count = len(state_before["evolution_graph"]["edges"])
    expected_fm_count = len(state_before["evolution_graph"]["failure_modes"])
    assert expected_diag_count >= 2
    assert expected_edge_count >= 2
    assert expected_fm_count == 1

    # Default remains v1
    v1_out = tmp_path / "default_v1.zip"
    v1_res = compile_proof_bundle(run_dir, v1_out, format="zip")
    assert v1_res["verification_level"] == VERIFICATION_LEVEL
    assert verify_proof_bundle(v1_out)["verification_level"] == VERIFICATION_LEVEL

    # Compile v2
    ms_path = ws / "manuscript.json"
    write_json(
        ms_path,
        {
            "title": "ODE Convergence v2",
            "sections": [
                {
                    "heading": "Results",
                    "body": f"Verified observation {final['claims'][0]['observation_refs'][1]}.",
                }
            ],
        },
    )
    v2_out = tmp_path / ("bundle_v2.zip" if fmt == "zip" else "bundle_v2_dir")
    compiled = compile_proof_bundle(
        run_dir,
        v2_out,
        format=fmt,
        manuscript_json=ms_path,
        bundle_version="v2",
    )
    assert compiled["status"] == "compiled"
    assert compiled["verification_level"] == VERIFICATION_LEVEL_V2
    assert compiled["bundle_version"] == "v2"
    assert compiled["sidecar_summary"] == {
        "diagnostic_count": expected_diag_count,
        "lineage_edge_count": expected_edge_count,
        "failure_mode_count": expected_fm_count,
    }

    # Copy to isolated path and delete entire author workspace
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    isolated_bundle = isolated / v2_out.name
    if fmt == "zip":
        shutil.copy2(v2_out, isolated_bundle)
    else:
        shutil.copytree(v2_out, isolated_bundle)
    shutil.rmtree(ws)
    assert not project.exists()
    assert not run_dir.exists()

    verified = verify_proof_bundle(isolated_bundle)
    assert verified["ok"] is True, verified.get("reason")
    assert verified["verification_level"] == VERIFICATION_LEVEL_V2
    assert verified["bundle_version"] == "v2"
    assert verified["holdout_labels_excluded"] is True
    assert verified["diagnostic_count"] == expected_diag_count
    assert verified["lineage_edge_count"] == expected_edge_count
    assert verified["failure_mode_count"] == expected_fm_count
    assert verified["manuscript_gate"]["passed"] is True

    # Inspect members for v2 artifacts and zero host-path leakage
    if fmt == "zip":
        with zipfile.ZipFile(isolated_bundle, "r") as zf:
            names = set(zf.namelist())
            assert f"diagnostics/{diag_id}.json" in names
            assert f"revisions/{extra_rev}/revision.json" in names
            assert "sidecars/evolution-sidecar.json" in names
            assert "claims/live-compiler-state.json" in names
            manifest = json.loads(zf.read("proof-bundle.json").decode("utf-8"))
            live_state = json.loads(zf.read("claims/live-compiler-state.json").decode("utf-8"))
    else:
        assert (isolated_bundle / "diagnostics" / f"{diag_id}.json").is_file()
        assert (isolated_bundle / "revisions" / extra_rev / "revision.json").is_file()
        assert (isolated_bundle / "sidecars" / "evolution-sidecar.json").is_file()
        assert (isolated_bundle / "claims" / "live-compiler-state.json").is_file()
        manifest = read_json(isolated_bundle / "proof-bundle.json")
        live_state = read_json(isolated_bundle / "claims" / "live-compiler-state.json")

    assert manifest["schema_version"] == BUNDLE_SCHEMA_VERSION_V2
    assert manifest["verification_level"] == VERIFICATION_LEVEL_V2
    assert str(tmp_path) not in json.dumps(live_state)


def test_proof_bundle_v2_tamper_and_leakage_rejection_and_cli(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    project, run_dir, _, extra_rev = _seed_ode_study(ws, run=True, confirm=True, with_extra_rev=True)
    study_id = read_json(run_dir / "research.json")["study_id"]
    diag_id = _seed_sidecars_and_diag(project, run_dir, study_id, extra_rev)

    cli_zip = tmp_path / "cli_v2.zip"
    rc = cli_main([
        "research", "bundle", "export",
        str(run_dir), str(cli_zip),
        "--bundle-version", "v2",
    ])
    assert rc == 0
    assert verify_proof_bundle(cli_zip)["verification_level"] == VERIFICATION_LEVEL_V2

    def assert_bad(label: str, mutator):
        bad = tmp_path / f"bad_{label}.zip"
        _mutate_zip(cli_zip, bad, mutator)
        res = verify_proof_bundle(bad)
        assert res["ok"] is False, f"{label} should fail verification"
        assert res["verification_level"] == VERIFICATION_LEVEL_V2

    # Tamper DIAG-*.json
    def tamper_diag(entries):
        key = f"diagnostics/{diag_id}.json"
        obj = json.loads(entries[key].decode("utf-8"))
        obj["n_rows"] = 999
        entries[key] = (canonical(obj) + "\n").encode("utf-8")

    assert_bad("diag_tamper", tamper_diag)

    # Tamper evolution-sidecar.json
    def tamper_sidecar(entries):
        obj = json.loads(entries["sidecars/evolution-sidecar.json"].decode("utf-8"))
        obj["lineage_sidecar"] = []
        entries["sidecars/evolution-sidecar.json"] = (canonical(obj) + "\n").encode("utf-8")

    assert_bad("sidecar_tamper", tamper_sidecar)

    # Tamper live-compiler-state.json
    def tamper_live(entries):
        obj = json.loads(entries["claims/live-compiler-state.json"].decode("utf-8"))
        obj["global_liveness"] = "tampered"
        entries["claims/live-compiler-state.json"] = (canonical(obj) + "\n").encode("utf-8")

    assert_bad("live_tamper", tamper_live)

    # Host path leakage in claims/*.json (even if manifest hash updated)
    def inject_host_path(entries):
        obj = json.loads(entries["claims/live-compiler-state.json"].decode("utf-8"))
        obj["integrity_reason"] = "/home/alice/secret_workspace"
        entries["claims/live-compiler-state.json"] = (canonical(obj) + "\n").encode("utf-8")

    assert_bad("host_path_leak", inject_host_path)

    # Forbidden key in sidecar (compile-time check)
    store = ResearchStore(run_dir / "research.sqlite")
    try:
        store._unsafe_conn.execute(
            "UPDATE diagnostic_sidecar SET summary_json = ? WHERE diag_id = ?",
            ('{"holdout_rows": [1, 2]}', diag_id),
        )
        store._unsafe_conn.commit()
    finally:
        store.close()

    with pytest.raises(ProtocolError):
        compile_proof_bundle(run_dir, tmp_path / "should_fail.zip", bundle_version="v2")


def test_http_proof_bundle_v2_and_compile_preview_readonly(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    project, run_dir, final, extra_rev = _seed_ode_study(ws, run=True, confirm=True, with_extra_rev=True)
    study_id = read_json(run_dir / "research.json")["study_id"]
    diag_id = _seed_sidecars_and_diag(project, run_dir, study_id, extra_rev)
    obs_id = final["claims"][0]["observation_refs"][1]
    claim_id = final["claims"][0]["claim_id"]

    # Launch server strictly in read-only mode (trusted_local=False)
    server = Workstation(("127.0.0.1", 0), project, research_runs=[run_dir], trusted_local=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(f"{base}/api/session", timeout=5) as resp:
            token = json.load(resp)["token"]

        # 1. GET /api/research exposes diagnostics, evidence_sources, live_compiler
        req_res = urllib.request.Request(f"{base}/api/research", headers={"X-Popper-Token": token})
        with urllib.request.urlopen(req_res, timeout=5) as resp:
            research_payload = json.load(resp)
        run_proj = research_payload["runs"][0]
        assert any(d["diag_id"] == diag_id for d in run_proj["diagnostics"])
        assert obs_id in run_proj["evidence_sources"]["observations"]
        assert run_proj["live_compiler"]["study_id"] == study_id

        # 2. GET /api/v1/research/{study_id}/proof-bundle?version=v2 + verify
        req_v2 = urllib.request.Request(
            f"{base}/api/v1/research/{study_id}/proof-bundle?version=v2",
            headers={"X-Popper-Token": token},
        )
        with urllib.request.urlopen(req_v2, timeout=10) as resp:
            assert resp.status == 200
            zip_v2 = resp.read()
            sha_v2 = resp.headers.get("X-Popper-Bundle-SHA256")
        assert sha_v2

        verify_req = urllib.request.Request(
            f"{base}/api/v1/research/proof-bundle/verify",
            method="POST",
            data=json.dumps({
                "schema_version": "1.0",
                "bundle_b64": base64.b64encode(zip_v2).decode("ascii"),
            }).encode("utf-8"),
            headers={"X-Popper-Token": token, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(verify_req, timeout=10) as resp:
            verify_body = json.load(resp)["data"]
        assert verify_body["ok"] is True
        assert verify_body["verification_level"] == VERIFICATION_LEVEL_V2
        assert verify_body["diagnostic_count"] == len(run_proj["diagnostics"])
        assert verify_body["lineage_edge_count"] == len(run_proj["evolution_graph"]["edges"])
        assert verify_body["failure_mode_count"] == len(run_proj["evolution_graph"]["failure_modes"])

        # Invalid/repeated ?version -> 400 INVALID_REQUEST
        for bad_q in ("?version=v3", "?version=", "?version=v1&version=v2"):
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base}/api/v1/research/{study_id}/proof-bundle{bad_q}",
                        headers={"X-Popper-Token": token},
                    ),
                    timeout=5,
                )
            assert err.value.code == 400
            err_body = json.loads(err.value.read().decode("utf-8"))
            assert err_body["error"]["code"] == "invalid_request"

        # 3. POST /api/v1/research/{study_id}/compile-preview in ?mode=ro
        preview_url = f"{base}/api/v1/research/{study_id}/compile-preview"
        db_hash_before = file_hash(run_dir / "research.sqlite")
        files_before = sorted(str(p.relative_to(ws)) for p in ws.rglob("*") if p.is_file())

        # Missing token -> 403
        with pytest.raises(urllib.error.HTTPError) as no_tok:
            urllib.request.urlopen(
                urllib.request.Request(
                    preview_url,
                    method="POST",
                    data=json.dumps({"schema_version": "1.0", "text": "test"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                ),
                timeout=5,
            )
        assert no_tok.value.code == 403

        # Cross-origin -> 403
        with pytest.raises(urllib.error.HTTPError) as bad_origin:
            urllib.request.urlopen(
                urllib.request.Request(
                    preview_url,
                    method="POST",
                    data=json.dumps({"schema_version": "1.0", "text": "test"}).encode("utf-8"),
                    headers={
                        "X-Popper-Token": token,
                        "Origin": "https://evil.example",
                        "Content-Type": "application/json",
                    },
                ),
                timeout=5,
            )
        assert bad_origin.value.code == 403

        # Unknown study_id -> 404
        with pytest.raises(urllib.error.HTTPError) as not_found:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/v1/research/STU-does-not-exist/compile-preview",
                    method="POST",
                    data=json.dumps({"schema_version": "1.0", "text": "test"}).encode("utf-8"),
                    headers={"X-Popper-Token": token, "Content-Type": "application/json"},
                ),
                timeout=5,
            )
        assert not_found.value.code == 404

        # Invalid envelopes -> 400
        for bad_env in (
            {"schema_version": "2.0", "text": "hi"},
            {"schema_version": "1.0", "text": "hi", "extra": 1},
            {"schema_version": "1.0", "text": 123},
            {"schema_version": "1.0", "manuscript": "not-dict"},
            {"schema_version": "1.0"},
        ):
            with pytest.raises(urllib.error.HTTPError) as bad_req:
                urllib.request.urlopen(
                    urllib.request.Request(
                        preview_url,
                        method="POST",
                        data=json.dumps(bad_env).encode("utf-8"),
                        headers={"X-Popper-Token": token, "Content-Type": "application/json"},
                    ),
                    timeout=5,
                )
            assert bad_req.value.code == 400

        # Valid text gate_failed (DIAG-* alone on numeric claim) still returns HTTP 200
        with urllib.request.urlopen(
            urllib.request.Request(
                preview_url,
                method="POST",
                data=json.dumps({
                    "schema_version": "1.0",
                    "text": f"误差降低 25% [[ev:{diag_id}]]。",
                }).encode("utf-8"),
                headers={"X-Popper-Token": token, "Content-Type": "application/json"},
            ),
            timeout=10,
        ) as resp:
            assert resp.status == 200
            gate_fail_body = json.load(resp)["data"]
        assert gate_fail_body["status"] == "gate_failed"
        assert gate_fail_body["gate_result"]["passed"] is False

        # Valid manuscript envelope -> HTTP 200 (using non-invalidated dev observation + matching value)
        dev_obs_id = next(
            oid for oid, meta in run_proj["evidence_sources"]["observations"].items()
            if meta.get("scope") == "dev"
        )
        dev_val = float(run_proj["evidence_sources"]["observations"][dev_obs_id]["value"])
        with urllib.request.urlopen(
            urllib.request.Request(
                preview_url,
                method="POST",
                data=json.dumps({
                    "schema_version": "1.0",
                    "manuscript": {
                        "title": "Readonly Preview",
                        "sections": [
                            {
                                "heading": "Results",
                                "body": f"Observed metric improvement delta {dev_val:.6g} [[ev:{dev_obs_id}]].",
                            }
                        ],
                    },
                }).encode("utf-8"),
                headers={"X-Popper-Token": token, "Content-Type": "application/json"},
            ),
            timeout=10,
        ) as resp:
            assert resp.status == 200
            pass_body = json.load(resp)["data"]
        assert pass_body["status"] == "passed"
        assert pass_body["ok"] is True

        # Zero files written in ?mode=ro
        assert file_hash(run_dir / "research.sqlite") == db_hash_before
        files_after = sorted(str(p.relative_to(ws)) for p in ws.rglob("*") if p.is_file())
        assert files_after == files_before
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_http_materialize_with_research_run_enforces_manuscript_context(tmp_path):
    ws = tmp_path / "mat_ws"
    ws.mkdir()
    project, run_dir, final = _seed_ode_study(ws, run=True, confirm=True)
    state = read_research_state(run_dir)
    dev_obs_id = next(
        oid for oid, meta in state["evidence_sources"]["observations"].items()
        if meta.get("scope") == "dev"
    )
    dev_val = float(state["evidence_sources"]["observations"][dev_obs_id]["value"])

    server = Workstation(("127.0.0.1", 0), project, research_runs=[run_dir], trusted_local=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(f"{base}/api/session", timeout=5) as resp:
            token = json.load(resp)["token"]

        # Forged number with valid OBS-* should be rejected with 409 gate_failed
        bad_req = urllib.request.Request(
            f"{base}/api/materialize",
            method="POST",
            data=json.dumps({
                "manuscript": {
                    "title": "Forged Value",
                    "sections": [
                        {
                            "heading": "Results",
                            "body": f"Improved by 9999.5 ms [[ev:{dev_obs_id}]].",
                        }
                    ],
                },
                "template": "md",
                "disclosure": "nature",
            }).encode("utf-8"),
            headers={"X-Popper-Token": token, "Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(bad_req, timeout=5)
        assert err.value.code == 409
        body = json.loads(err.value.read().decode("utf-8"))
        assert body["writing_gate"] == "gate_failed"
        assert any(p["type"] == "数值与证据不一致" for p in body["problems"])

        # Valid citation with matching value passes -> 200 materialized
        good_req = urllib.request.Request(
            f"{base}/api/materialize",
            method="POST",
            data=json.dumps({
                "manuscript": {
                    "title": "Valid Value",
                    "sections": [
                        {
                            "heading": "Results",
                            "body": f"Observed metric delta {dev_val:.6g} [[ev:{dev_obs_id}]].",
                        }
                    ],
                },
                "template": "md",
                "disclosure": "nature",
            }).encode("utf-8"),
            headers={"X-Popper-Token": token, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(good_req, timeout=5) as resp:
            assert resp.status == 200
            ok_body = json.load(resp)
        assert ok_body["status"] == "materialized"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_proof_bundle_v2_multi_child_revisions_deterministic_regardless_of_dict_order(tmp_path):
    """Regression for M7.5 LH01 s2: multiple child revisions of the same parent must
    yield identical liveness_reasons order at compile_proof_bundle and verify_proof_bundle time."""
    from popper.research.evidence_binding import compile_live_evidence_from_bundle

    ws = tmp_path / "ws"
    ws.mkdir()
    project, run_dir, _final, rev_parent = _seed_ode_study(
        ws, run=True, confirm=False, with_extra_rev=True
    )
    study_id = read_json(run_dir / "research.json")["study_id"]
    rev_store = RevisionStore(run_dir / "revisions")
    parent_manifest = rev_store.verify(rev_parent)
    code_rel = sorted(parent_manifest["files"])[0]
    parent_file = run_dir / "revisions" / rev_parent / "code" / code_rel
    parent_src = parent_file.read_text(encoding="utf-8")
    parent_sha = file_hash(parent_file)
    hid = parent_manifest["identity"]["hypothesis_id"]
    did = parent_manifest["identity"]["design_id"]

    # Create two distinct child revisions of the same parent revision
    child1 = rev_store.create(
        project,
        hid,
        did,
        [CodeEdit(code_rel, parent_src + "\nCHILD_VARIANT = 1\n", parent_sha)],
        actor="tester",
        parent_revision_id=rev_parent,
    )["revision_id"]
    child2 = rev_store.create(
        project,
        hid,
        did,
        [CodeEdit(code_rel, parent_src + "\nCHILD_VARIANT = 2\n", parent_sha)],
        actor="tester",
        parent_revision_id=rev_parent,
    )["revision_id"]
    hi_rev, lo_rev = (child1, child2) if child1 > child2 else (child2, child1)

    # Record lineage edges with the lexicographically larger child FIRST so BFS discovery
    # order in compile_proof_bundle differs from sorted(files) order in verify_proof_bundle.
    store = ResearchStore(run_dir / "research.sqlite")
    try:
        store.lineage.add_edge(
            study_id=study_id,
            source_kind="code_revision",
            source_id=rev_parent,
            relation="mutated_to",
            target_kind="code_revision",
            target_id=hi_rev,
        )
        store.lineage.add_edge(
            study_id=study_id,
            source_kind="code_revision",
            source_id=rev_parent,
            relation="mutated_to",
            target_kind="code_revision",
            target_id=lo_rev,
        )
    finally:
        store.close()

    # 1. Direct order-independence check on compile_live_evidence_from_bundle
    manifest = read_json(run_dir / "research.json")
    rev_map_forward = {r: rev_store.verify(r) for r in (rev_parent, lo_rev, hi_rev)}
    rev_map_reverse = {r: rev_store.verify(r) for r in (hi_rev, lo_rev, rev_parent)}
    state_fwd = compile_live_evidence_from_bundle(
        run_dir / "research.sqlite", manifest, [], rev_map_forward
    )
    state_rev = compile_live_evidence_from_bundle(
        run_dir / "research.sqlite", manifest, [], rev_map_reverse
    )
    assert state_fwd == state_rev

    # 2. Full Proof Bundle v2 compile + offline verify must succeed
    out_zip = tmp_path / "multi_child_v2.zip"
    summary = compile_proof_bundle(run_dir, out_zip, format="zip", bundle_version="v2")
    assert summary["status"] == "compiled"
    verified = verify_proof_bundle(out_zip)
    assert verified["ok"] is True, verified
    assert verified["verification_level"] == VERIFICATION_LEVEL_V2
