"""M5-3 tests: Per-DB Schema v3 migration, non-event sidecar tables, and v2 readonly safety."""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from popper.core import ProtocolError, digest, file_hash, initialize, read_json
from popper.research.controller import ResearchController
from popper.research.schema import (
    BUDGET_SCHEMA_VERSION,
    HOLDOUT_SCHEMA_VERSION,
    RESEARCH_SCHEMA_VERSION,
    STATE_SCHEMA_VERSION,
    migrate_research,
    schema_version,
)
from popper.research.store import ResearchStore
from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project


def _build_concluded_study(root: Path) -> tuple[Path, Path, str]:
    project = root / "project"
    run_dir = root / "research"
    copy_registered_project(EXAMPLES / "ode-convergence", project)
    initialize(project)
    ResearchController.initialize(project, run_dir)
    ctrl = ResearchController(run_dir)
    try:
        ctrl.run(trusted_local=True, max_steps=2)
    finally:
        ctrl.close()
    study_id = read_json(run_dir / "research.json")["study_id"]
    return project, run_dir, study_id


def _downgrade_to_v2_archive(db_path: Path) -> None:
    """Create a faithful v2 research.sqlite archive without v3 sidecar tables."""
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("DROP TABLE IF EXISTS diagnostic_sidecar")
            conn.execute("DROP TABLE IF EXISTS lineage_sidecar")
            conn.execute("DROP TABLE IF EXISTS failure_mode_ledger")
            conn.execute("PRAGMA user_version = 2")
    finally:
        conn.close()


def _db_authoritative_snapshot(db_path: Path) -> dict:
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        events = conn.execute(
            "SELECT seq, kind, entity_id, event_type, payload, writer, previous_hash, hash "
            "FROM events ORDER BY seq"
        ).fetchall()
        snapshots = conn.execute(
            "SELECT kind, entity_id, status, payload, writer, updated_seq "
            "FROM snapshots ORDER BY kind, entity_id"
        ).fetchall()
        meta = conn.execute("SELECT key, value FROM store_meta ORDER BY key").fetchall()
        return {"events": events, "snapshots": snapshots, "meta": meta}
    finally:
        conn.close()


def test_v2_to_v3_idempotent_migration_and_sidecar_integrity(tmp_path):
    _, run_dir, study_id = _build_concluded_study(tmp_path)
    db_path = run_dir / "research.sqlite"
    _downgrade_to_v2_archive(db_path)

    before = _db_authoritative_snapshot(db_path)
    conn = sqlite3.connect(db_path)
    try:
        assert schema_version(conn) == 2
        assert migrate_research(conn) == RESEARCH_SCHEMA_VERSION == 3
        assert schema_version(conn) == 3
        # Idempotent re-migration
        assert migrate_research(conn) == 3
        assert schema_version(conn) == 3
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"diagnostic_sidecar", "lineage_sidecar", "failure_mode_ledger"} <= tables
    finally:
        conn.close()

    after_migrate = _db_authoritative_snapshot(db_path)
    assert after_migrate == before

    store = ResearchStore(db_path)
    try:
        assert store.verify()["ok"] is True
        hyps = store.list("hypothesis")
        cand = next(h for h in hyps if not h["hypothesis_id"].startswith("H-control-"))
        hid = cand["hypothesis_id"]
        hver = cand["version"]
        runs = [r for r in store.list("run") if r.get("study_id") == study_id]
        run_id = runs[0]["run_id"]
        design_id = runs[0]["design_id"]
        obs_id = store.list("observation")[0]["observation_id"]

        diag_res = store.diagnostic_sidecars.upsert(
            diag_id="DIAG-" + digest({"study": study_id, "run": run_id})[:16],
            study_id=study_id,
            run_id=run_id,
            design_id=design_id,
            hypothesis_id=hid,
            hypothesis_version=hver,
            source_split="dev",
            artifact_sha256="a" * 64,
            summary={"feature_error_signals": [{"feature_index": 0, "feature_name": "step_size"}]},
        )
        assert diag_res["status"] == "recorded"

        edge_res = store.lineage.add_edge(
            study_id=study_id,
            source_kind="run",
            source_id=run_id,
            relation="diagnosed_as",
            target_kind="diagnostic",
            target_id=diag_res["diag_id"],
            metadata={"note": "v3 sidecar edge"},
        )
        assert edge_res["status"] == "recorded"

        pat_res = store.failure_modes.record(
            study_id=study_id,
            hypothesis_id=hid,
            hypothesis_version=hver,
            design_id=design_id,
            source_split="dev",
            failure_kind="refuted_judgment",
            pattern={"config_signature": {"alpha": 1}, "reason": "residual error on dev"},
            evidence_refs=[obs_id],
            diagnostic_refs=[diag_res["diag_id"]],
        )
        assert pat_res["status"] == "recorded"

        # Sidecar writers reject confirmation/test splits
        with pytest.raises(ProtocolError):
            store.failure_modes.record(
                study_id=study_id,
                hypothesis_id=hid,
                hypothesis_version=hver,
                source_split="confirmation",
                failure_kind="refuted_judgment",
                pattern={"reason": "forbidden"},
            )

        assert len(store.list_diagnostic_sidecars(study_id)) == 1
        assert len(store.list_lineage_edges(study_id)) == 1
        assert len(store.list_failure_modes(study_id)) == 1
        assert store.verify()["ok"] is True
    finally:
        store.close()

    after_sidecars = _db_authoritative_snapshot(db_path)
    assert after_sidecars == before


def test_unmigrated_v2_readonly_queries_return_empty_and_preserve_sha256(tmp_path):
    assert (STATE_SCHEMA_VERSION, BUDGET_SCHEMA_VERSION, HOLDOUT_SCHEMA_VERSION, RESEARCH_SCHEMA_VERSION) == (2, 2, 2, 3)

    _, run_dir, study_id = _build_concluded_study(tmp_path)
    db_path = run_dir / "research.sqlite"
    _downgrade_to_v2_archive(db_path)
    sha_before = file_hash(db_path)

    store = ResearchStore(db_path, readonly=True)
    try:
        assert schema_version(store._unsafe_conn) == 2
        assert store.list_diagnostic_sidecars(study_id) == []
        assert store.list_lineage_edges(study_id) == []
        assert store.list_failure_modes(study_id) == []
        assert store.verify()["ok"] is True

        with pytest.raises(ProtocolError, match="只读"):
            store.lineage.add_edge(
                study_id=study_id,
                source_kind="study",
                source_id=study_id,
                relation="followup_lineage",
                target_kind="study",
                target_id=study_id,
            )
    finally:
        store.close()

    assert file_hash(db_path) == sha_before
