"""M5-3 tests: Read-only opening guarantees across MCP, Controller, CLI, and readout + .popper-index isolation."""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
from pathlib import Path

import pytest

from popper.cli import main as cli_main
from popper.core import ProtocolError, file_hash, initialize, read_json
from popper.mcp_server import MCPServer, PopperMCPServer
from popper.research.controller import ResearchController
from popper.research.knowledge_index import rebuild_knowledge_index
from popper.research.readout import read_research_state
from popper.research.schema import schema_version
from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project


def _build_unmigrated_v2_archive(root: Path, *, run_step: bool = True) -> tuple[Path, Path, str]:
    project = root / "project"
    run_dir = root / "research"
    copy_registered_project(EXAMPLES / "ode-convergence", project)
    initialize(project)
    ResearchController.initialize(project, run_dir)
    if run_step:
        ctrl = ResearchController(run_dir)
        try:
            ctrl.run(trusted_local=True, max_steps=1)
        finally:
            ctrl.close()

    # Downgrade research.sqlite to v2 and remove optional sidecar directories to ensure
    # read-only previews neither migrate the DB nor create jobs/revisions/memory dirs.
    db_path = run_dir / "research.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("DROP TABLE IF EXISTS diagnostic_sidecar")
            conn.execute("DROP TABLE IF EXISTS lineage_sidecar")
            conn.execute("DROP TABLE IF EXISTS failure_mode_ledger")
            conn.execute("PRAGMA user_version = 2")
    finally:
        conn.close()

    dirs_to_remove = ("jobs", "revisions", "memory") if run_step else ("jobs", "revisions", "memory", "evaluations")
    for sub in dirs_to_remove:
        target = run_dir / sub
        if target.exists():
            import shutil
            shutil.rmtree(target)

    study_id = read_json(run_dir / "research.json")["study_id"]
    return project, run_dir, study_id


def _rpc(server, req_id, method: str, params=None):
    msg = {"jsonrpc": "2.0", "method": method, "id": req_id}
    if params is not None:
        msg["params"] = params
    return server.handle_message(msg)


def test_readonly_paths_preserve_v2_sha256_and_create_no_sidecar_dirs(tmp_path):
    project, run_dir, study_id = _build_unmigrated_v2_archive(tmp_path)
    db_path = run_dir / "research.sqlite"
    state_db = project / ".popper" / "state.db"
    db_sha_before = file_hash(db_path)
    state_sha_before = file_hash(state_db)

    # 1-3. MCPServer v2 read-only tools
    mcp_v2 = MCPServer([tmp_path], default_project=project, default_run_dir=run_dir)
    res_preview = _rpc(mcp_v2, 1, "tools/call", {"name": "popper_context_preview", "arguments": {}})
    assert "error" not in res_preview, res_preview
    assert res_preview["result"]["structuredContent"]["objective"]

    res_status = _rpc(mcp_v2, 2, "tools/call", {"name": "popper_study_status", "arguments": {}})
    assert "error" not in res_status, res_status
    assert res_status["result"]["structuredContent"]["study_id"] == study_id

    res_verify = _rpc(mcp_v2, 3, "tools/call", {"name": "popper_verify_store", "arguments": {}})
    assert "error" not in res_verify, res_verify
    assert res_verify["result"]["structuredContent"]["ok"] is True

    # 4. Legacy PopperMCPServer popper.preview_context
    mcp_legacy = PopperMCPServer([tmp_path])
    res_leg = _rpc(
        mcp_legacy,
        4,
        "tools/call",
        {"name": "popper.preview_context", "arguments": {"run_dir": str(run_dir)}},
    )
    assert "error" not in res_leg, res_leg
    assert res_leg["result"]["structuredContent"]["objective"]

    # 5. readout.read_research_state
    ro_state = read_research_state(run_dir)
    assert ro_state["ok"] is True
    assert ro_state["evolution_graph"]["edges"] == []
    assert ro_state["evolution_graph"]["failure_modes"] == []

    # 6. ResearchController(..., readonly=True)
    ro_ctrl = ResearchController(run_dir, readonly=True)
    try:
        assert ro_ctrl.manifest["study_id"] == study_id
        assert ro_ctrl.status()["integrity"]["ok"] is True
    finally:
        ro_ctrl.close()

    # 7-8. CLI `research status --brief` and `research plan --context-only`
    for argv in (
        ["research", "status", str(run_dir), "--brief"],
        ["research", "plan", str(run_dir), "--context-only"],
    ):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(argv)
        assert rc == 0
        assert json.loads(buf.getvalue())

    # Assert 0 byte changes and 0 created sidecar directories/files
    assert file_hash(db_path) == db_sha_before
    assert file_hash(state_db) == state_sha_before
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        assert schema_version(conn) == 2
    finally:
        conn.close()

    assert not (run_dir / "jobs").exists()
    assert not (run_dir / "revisions").exists()
    assert not (run_dir / "memory").exists()
    assert not (run_dir / "memory" / "artifacts").exists()
    assert not (tmp_path / ".popper-index" / "knowledge.sqlite").exists()


def test_readonly_paths_do_not_create_absent_evaluations_dir(tmp_path):
    project, run_dir, study_id = _build_unmigrated_v2_archive(tmp_path, run_step=False)
    assert not (run_dir / "evaluations").exists()
    db_sha_before = file_hash(run_dir / "research.sqlite")
    state_sha_before = file_hash(project / ".popper" / "state.db")

    mcp_v2 = MCPServer([tmp_path], default_project=project, default_run_dir=run_dir)
    res_preview = _rpc(mcp_v2, 1, "tools/call", {"name": "popper_context_preview", "arguments": {}})
    assert "error" not in res_preview, res_preview

    mcp_legacy = PopperMCPServer([tmp_path])
    res_leg = _rpc(
        mcp_legacy,
        2,
        "tools/call",
        {"name": "popper.preview_context", "arguments": {"run_dir": str(run_dir)}},
    )
    assert "error" not in res_leg, res_leg

    ro_ctrl = ResearchController(run_dir, readonly=True)
    try:
        assert ro_ctrl.manifest["study_id"] == study_id
        assert ro_ctrl.status()["integrity"]["ok"] is True
    finally:
        ro_ctrl.close()

    assert read_research_state(run_dir)["ok"] is True

    for argv in (
        ["research", "status", str(run_dir), "--brief"],
        ["research", "plan", str(run_dir), "--context-only"],
    ):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(argv)
        assert rc == 0
        assert json.loads(buf.getvalue())

    assert not (run_dir / "evaluations").exists()
    assert not (run_dir / "jobs").exists()
    assert not (run_dir / "revisions").exists()
    assert not (run_dir / "memory").exists()
    assert file_hash(run_dir / "research.sqlite") == db_sha_before
    assert file_hash(project / ".popper" / "state.db") == state_sha_before


def test_readonly_controller_rejects_all_mutating_calls(tmp_path):
    _project, run_dir, _ = _build_unmigrated_v2_archive(tmp_path)
    ctrl = ResearchController(run_dir, readonly=True)
    try:
        cand_id = ctrl.manifest["candidate_hypothesis_ids"][0]
        with pytest.raises(ProtocolError, match="只读"):
            ctrl.run(trusted_local=True)
        with pytest.raises(ProtocolError, match="只读"):
            ctrl.confirm(trusted_local=True)
        with pytest.raises(ProtocolError, match="只读"):
            ctrl.execute_registered_candidate(cand_id, expected_version=1, trusted_local=True)
        with pytest.raises(ProtocolError, match="只读"):
            ctrl.revise_registered_hypothesis(
                cand_id,
                mechanism="m",
                applicability="a",
                predictions=["p"],
                evidence_refs=[],
                expected_version=1,
            )
        with pytest.raises(ProtocolError, match="只读"):
            ctrl.prepare_registered_selection()
        with pytest.raises(ProtocolError, match="只读"):
            ctrl.prepare_external_confirmation()
        with pytest.raises(ProtocolError, match="只读"):
            ctrl.accept_external_confirmation({})
        with pytest.raises(ProtocolError, match="只读"):
            ctrl.implement(cand_id)
        with pytest.raises(ProtocolError, match="只读"):
            ctrl.execute_registered_design("D-1")
    finally:
        ctrl.close()


def test_mcp_blocks_popper_index_paths_in_tools_and_resources(tmp_path):
    project, run_dir, _study_id = _build_unmigrated_v2_archive(tmp_path)
    index_dir = tmp_path / ".popper-index"
    index_db = index_dir / "knowledge.sqlite"
    rebuild_knowledge_index([run_dir], index_db)
    assert index_db.is_file()
    (index_dir / "knowledge.sqlite-wal").write_bytes(b"wal-bytes")
    (index_dir / "knowledge.sqlite-shm").write_bytes(b"shm-bytes")
    (index_dir / "probe.json").write_text('{"title": "secret"}', encoding="utf-8")

    mcp_v2 = MCPServer([tmp_path], default_project=project, default_run_dir=run_dir)
    mcp_legacy = PopperMCPServer([tmp_path])

    for bad_path in (
        str(index_db),
        str(index_dir / "knowledge.sqlite-wal"),
        str(index_dir / "knowledge.sqlite-shm"),
        str(index_dir / "probe.json"),
        str(index_dir),
    ):
        r1 = _rpc(mcp_v2, 10, "tools/call", {"name": "popper_check_manuscript", "arguments": {"manuscript_path": bad_path}})
        assert "error" in r1
        r2 = _rpc(mcp_v2, 11, "tools/call", {"name": "popper_verify_proof", "arguments": {"bundle_path": bad_path}})
        assert "error" in r2
        r3 = _rpc(mcp_v2, 12, "tools/call", {"name": "popper_study_status", "arguments": {"run_dir": bad_path}})
        assert "error" in r3
        r4 = _rpc(mcp_legacy, 13, "tools/call", {"name": "popper.intake_inspect", "arguments": {"project_dir": bad_path}})
        assert "error" in r4

    for bad_uri in (
        "popper://intake/.popper-index/data-card",
        "popper://study/.popper-index/status",
        "popper://intake/knowledge.sqlite/data-card",
    ):
        res_v2 = _rpc(mcp_v2, 20, "resources/read", {"uri": bad_uri})
        assert "error" in res_v2
        res_leg = _rpc(mcp_legacy, 21, "resources/read", {"uri": bad_uri})
        assert "error" in res_leg

    listed = _rpc(mcp_v2, 22, "resources/list", {})
    assert "error" not in listed
    for item in listed["result"]["resources"]:
        assert ".popper-index" not in item["uri"]
        assert "knowledge.sqlite" not in item["uri"]
