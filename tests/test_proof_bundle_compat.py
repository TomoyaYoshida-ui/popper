"""M5-3 tests: Proof Bundle v1 forward/backward compatibility across v2 and v3 schemas."""
from __future__ import annotations

import json
import shutil
import sqlite3
import zipfile
from pathlib import Path

import pytest

from popper.core import digest, initialize, read_json, write_json
from popper.research.controller import ResearchController
from popper.research.intake import intake
from popper.research.memory_context import record_memory_entry
from popper.research.proof_bundle import compile_proof_bundle, verify_proof_bundle
from popper.research.schema import schema_version
from popper.research.store import ResearchStore
from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project


def _seed_concluded_ode(workspace: Path) -> tuple[Path, Path, dict]:
    project = workspace / "project"
    run_dir = workspace / "research"
    copy_registered_project(EXAMPLES / "ode-convergence", project)
    (project / "observations.csv").write_text(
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
        source_note="pb-compat-fixture",
        target_column="label",
        train_ratio="0.600000",
        dev_ratio="0.200000",
        holdout_ratio="0.200000",
    )
    initialize(project)
    ResearchController.initialize(project, run_dir)
    ctrl = ResearchController(run_dir)
    try:
        ctrl.run(trusted_local=True, max_steps=2)
        final = ctrl.confirm(trusted_local=True)
    finally:
        ctrl.close()
    return project, run_dir, final


def _downgrade_to_v2(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("DROP TABLE IF EXISTS diagnostic_sidecar")
            conn.execute("DROP TABLE IF EXISTS lineage_sidecar")
            conn.execute("DROP TABLE IF EXISTS failure_mode_ledger")
            conn.execute("PRAGMA user_version = 2")
    finally:
        conn.close()


@pytest.mark.parametrize("fmt", ["zip", "dir"])
@pytest.mark.parametrize("schema_mode", ["v2_unmigrated", "v3_with_sidecars"])
def test_proof_bundle_v1_verifies_for_v2_and_v3_after_workspace_deletion(tmp_path, fmt, schema_mode):
    workspace = tmp_path / "author_ws"
    workspace.mkdir()
    project, run_dir, final = _seed_concluded_ode(workspace)
    db_path = run_dir / "research.sqlite"
    study_id = read_json(run_dir / "research.json")["study_id"]

    if schema_mode == "v2_unmigrated":
        _downgrade_to_v2(db_path)
        conn = sqlite3.connect(db_path)
        try:
            assert schema_version(conn) == 2
        finally:
            conn.close()
    else:
        store = ResearchStore(db_path)
        try:
            assert schema_version(store._unsafe_conn) == 3
            cand_hid = final["claims"][0]["hypothesis_id"]
            cand_ver = final["claims"][0]["hypothesis_version"]
            design_id = final["claims"][0]["design_id"]
            dev_run = next(
                r for r in store.list("run")
                if r.get("design_id") == design_id and not r["run_id"].startswith("RUN-confirm-")
            )
            diag_id = "DIAG-" + digest({"study": study_id, "run": dev_run["run_id"]})[:16]
            store.diagnostic_sidecars.upsert(
                diag_id=diag_id,
                study_id=study_id,
                run_id=dev_run["run_id"],
                design_id=design_id,
                hypothesis_id=cand_hid,
                hypothesis_version=cand_ver,
                source_split="dev",
                artifact_sha256="b" * 64,
                summary={"note": "v3 sidecar diagnostic"},
            )
            store.lineage.add_edge(
                study_id=study_id,
                source_kind="run",
                source_id=dev_run["run_id"],
                relation="diagnosed_as",
                target_kind="diagnostic",
                target_id=diag_id,
            )
            store.failure_modes.record(
                study_id=study_id,
                hypothesis_id=cand_hid,
                hypothesis_version=cand_ver,
                design_id=design_id,
                source_split="dev",
                failure_kind="rejected_evolution",
                pattern={"reason": "sidecar pattern check"},
                diagnostic_refs=[diag_id],
            )
        finally:
            store.close()
        record_memory_entry(run_dir, "action_note", "auxiliary planning note", study_id=study_id)

    bundle_path = tmp_path / (f"bundle-{schema_mode}.zip" if fmt == "zip" else f"bundle-{schema_mode}")
    compiled = compile_proof_bundle(run_dir, bundle_path, format=fmt)
    assert compiled["status"] == "compiled"
    assert compiled["verification_level"] == "research_proof_bundle/v1"

    shutil.rmtree(workspace)
    assert not project.exists()
    assert not run_dir.exists()

    verified = verify_proof_bundle(bundle_path)
    assert verified["ok"] is True, verified.get("reason")
    assert verified["holdout_labels_excluded"] is True
    assert verified["verification_level"] == "research_proof_bundle/v1"
    assert verified["claim_count"] == 1


def test_proof_bundle_v1_tamper_detection_on_v2_and_v3(tmp_path):
    for mode in ("v2", "v3"):
        ws = tmp_path / f"ws_{mode}"
        ws.mkdir()
        _project, run_dir, _ = _seed_concluded_ode(ws)
        if mode == "v2":
            _downgrade_to_v2(run_dir / "research.sqlite")

        bundle_dir = tmp_path / f"bundle_{mode}_dir"
        compile_proof_bundle(run_dir, bundle_dir, format="dir")
        assert verify_proof_bundle(bundle_dir)["ok"] is True

        manifest_file = bundle_dir / "proof-bundle.json"
        data = read_json(manifest_file)
        data["study_outcome"] = "tampered"
        write_json(manifest_file, data)
        assert verify_proof_bundle(bundle_dir)["ok"] is False

        bundle_zip = tmp_path / f"bundle_{mode}.zip"
        compile_proof_bundle(run_dir, bundle_zip, format="zip")
        tampered_zip = tmp_path / f"bundle_{mode}_tampered.zip"
        with zipfile.ZipFile(bundle_zip, "r") as zin, zipfile.ZipFile(tampered_zip, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                raw = zin.read(item.filename)
                if item.filename == "proof-bundle.json":
                    parsed = json.loads(raw.decode("utf-8"))
                    parsed["study_outcome"] = "tampered"
                    raw = json.dumps(parsed).encode("utf-8")
                zout.writestr(item.filename, raw)
        assert verify_proof_bundle(tampered_zip)["ok"] is False
