"""M3 tests: `popper attach`, `PopperMCPServer` JSON-RPC tools/resources, security boundaries, and CLI smoke."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from popper.cli import main as cli_main
from popper.core import ProtocolError, canonical, digest, initialize, read_json, write_json
from popper.mcp_server import PROTOCOL_VERSION, PopperMCPServer
from popper.research.attach import SCHEMA_VERSION as ATTACH_SCHEMA, attach_workspace
from popper.research.controller import ResearchController
from popper.research.intake import intake
from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _seed_study_with_intake(root: Path, *, confirm: bool = True) -> tuple[Path, Path, str]:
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
        seed=11,
        source_note="mcp-fixture",
        target_column="label",
        train_ratio="0.600000",
        dev_ratio="0.200000",
        holdout_ratio="0.200000",
    )
    initialize(project)
    ResearchController.initialize(project, run_dir)
    controller = ResearchController(run_dir)
    try:
        if confirm:
            controller.run(trusted_local=True, max_steps=2)
            controller.confirm(trusted_local=True)
    finally:
        controller.close()
    study_id = read_json(run_dir / "research.json")["study_id"]
    return project, run_dir, study_id


def _rpc(server: PopperMCPServer, req_id, method: str, params=None):
    msg = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        msg["id"] = req_id
    if params is not None:
        msg["params"] = params
    return server.handle_message(msg)


# ---------------------------------------------------------------------------
# popper attach tests
# ---------------------------------------------------------------------------

def test_attach_discovery_is_readonly_and_inventories_heterogeneous_assets(tmp_path):
    ws = tmp_path / "lab_ws"
    (ws / "data").mkdir(parents=True)
    (ws / "src").mkdir()
    (ws / "docs").mkdir()

    (ws / "data" / "measurements.csv").write_text("x,y,label\n1,2,0\n3,4,1\n", encoding="utf-8")
    (ws / "data" / "records.json").write_text('[{"x": 1, "y": 2}]\n', encoding="utf-8")
    (ws / "data" / "features.parquet").write_bytes(b"PAR1dummy")
    (ws / "data" / "proteins.fasta").write_text(">seq1\nACDEFGHIK\n", encoding="utf-8")
    (ws / "src" / "train.py").write_text("def main():\n    pass\n", encoding="utf-8")
    (ws / "docs" / "paper.md").write_text("# Draft\n", encoding="utf-8")
    (ws / "docs" / "manuscript.tex").write_text("\\section{Intro}\n", encoding="utf-8")

    before = _snapshot_tree(ws)
    plan = attach_workspace(ws, apply=False)
    after = _snapshot_tree(ws)

    assert before == after
    assert plan["schema_version"] == ATTACH_SCHEMA
    assert plan["status"] == "plan_only"
    assert plan["trust"] == "unverified_discovery"
    datasets = {d["path"]: d["format"] for d in plan["detected"]["datasets"]}
    assert datasets == {
        "data/measurements.csv": "csv",
        "data/records.json": "json",
        "data/features.parquet": "parquet",
        "data/proteins.fasta": "fasta",
    }
    assert any(s["path"] == "src/train.py" and s["likely_entrypoint"] for s in plan["detected"]["experiment_scripts"])
    assert {m["path"] for m in plan["detected"]["manuscripts"]} == {"docs/paper.md", "docs/manuscript.tex"}
    assert set(plan["missing"]) >= {"holdout_seal", "experiment_json", "popper_state_db", "research_run"}
    assert not (ws / ".popper-attach.json").exists()
    assert not (ws / ".popper-intake").exists()


def test_attach_apply_seals_intake_never_invents_experiment_and_refuses_overwrite(tmp_path):
    # 1. Uncolumned dataset -> defaults to random split, seals .popper-intake/, no fake experiment.json
    ws_uncol = tmp_path / "uncolumned_ws"
    ws_uncol.mkdir()
    (ws_uncol / "seq.fasta").write_text(
        ">s1\nACDEFG\n>s2\nHIKLMN\n>s3\nPQRSTV\n>s4\nWYACDE\n>s5\nFGHIKL\n",
        encoding="utf-8",
    )
    res_uncol = attach_workspace(
        ws_uncol,
        apply=True,
        data="seq.fasta",
        source_note="uncolumned fasta",
        train_ratio="0.6",
        dev_ratio="0.2",
        holdout_ratio="0.2",
    )
    assert res_uncol["status"] == "attached"
    assert res_uncol["experiment_initialized"] is False
    assert not (ws_uncol / "experiment.json").exists()
    assert not (ws_uncol / "train.json").exists()
    assert (ws_uncol / ".popper-intake" / "holdout-seal.json").is_file()
    assert (ws_uncol / ".popper-intake" / "data-card.json").is_file()
    assert (ws_uncol / ".popper-attach.json").is_file()
    assert any("formulate" in cmd for cmd in res_uncol["next_steps"])

    # 2. Columned dataset with numeric ratios & target_column -> stratified default, refuses re-seal overwrite
    ws_col = tmp_path / "columned_ws"
    ws_col.mkdir()
    rows = ["x,label"] + [f"{i},{i % 2}" for i in range(20)]
    (ws_col / "table.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    res_col = attach_workspace(
        ws_col,
        apply=True,
        data="table.csv",
        target_column="label",
        source_note="columned csv",
        train_ratio=0.6,
        dev_ratio="0.2",
        holdout_ratio="0.2",
    )
    assert res_col["status"] == "attached"
    assert (ws_col / ".popper-intake" / "holdout-seal.json").is_file()

    with pytest.raises(ProtocolError, match="holdout-seal.json"):
        attach_workspace(ws_col, apply=True, data="table.csv")

    # 3. Existing valid experiment.json + splits -> initializes state.db and research run_dir, refuses overwrite
    ws_exp = tmp_path / "existing_exp_ws"
    copy_registered_project(EXAMPLES / "ode-convergence", ws_exp)
    run_dir = ws_exp / ".popper" / "run1"
    res_exp = attach_workspace(ws_exp, apply=True, run_dir=run_dir)
    assert res_exp["experiment_initialized_now"] is True
    assert res_exp["research_initialized"] is True
    assert (ws_exp / ".popper" / "state.db").is_file()
    assert (run_dir / "research.sqlite").is_file()

    with pytest.raises(ProtocolError, match="research.sqlite"):
        attach_workspace(ws_exp, apply=True, run_dir=run_dir)


# ---------------------------------------------------------------------------
# PopperMCPServer JSON-RPC, resources, tools, and security boundary tests
# ---------------------------------------------------------------------------

def test_mcp_stdio_jsonrpc_and_resources_no_stdout_pollution(tmp_path):
    ws = tmp_path / "mcp_ws"
    ws.mkdir()
    project, run_dir, study_id = _seed_study_with_intake(ws, confirm=True)
    server = PopperMCPServer([ws])

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": PROTOCOL_VERSION}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
        {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": f"popper://study/{study_id}/status"}},
        {"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": f"popper://study/{study_id}/claims"}},
        {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "popper://intake/project/data-card"}},
        {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "popper.study_status", "arguments": {"run_dir": str(run_dir)}}},
        {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "popper.preview_context", "arguments": {"run_dir": str(run_dir)}}},
        {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "popper.intake_inspect", "arguments": {"project_dir": str(project)}}},
    ]
    in_buf = io.StringIO("\n".join(json.dumps(req) for req in requests) + "\n")
    out_buf = io.StringIO()
    rc = server.serve(stdin=in_buf, stdout=out_buf)
    assert rc == 0

    lines = [line for line in out_buf.getvalue().splitlines() if line.strip()]
    # notifications/initialized produces no response -> 10 responses
    assert len(lines) == 10
    responses = {obj["id"]: obj for obj in (json.loads(line) for line in lines)}
    assert all(obj["jsonrpc"] == "2.0" and "error" not in obj for obj in responses.values())

    assert responses[1]["result"]["protocolVersion"] == PROTOCOL_VERSION
    tool_names = {t["name"] for t in responses[3]["result"]["tools"]}
    assert tool_names == {
        "popper.study_status",
        "popper.preview_context",
        "popper.intake_inspect",
        "popper.propose_hypothesis",
        "popper.create_design",
        "popper.compile_proof_bundle",
        "popper.verify_proof_bundle",
    }
    resource_uris = {r["uri"] for r in responses[4]["result"]["resources"]}
    assert {
        f"popper://study/{study_id}/status",
        f"popper://study/{study_id}/claims",
        "popper://intake/project/data-card",
    } <= resource_uris

    claims_payload = json.loads(responses[6]["result"]["contents"][0]["text"])
    assert len(claims_payload["claims"]) == 1
    card_payload = json.loads(responses[7]["result"]["contents"][0]["text"])
    assert "holdout_rows" not in json.dumps(card_payload)
    assert "holdout_labels" not in json.dumps(card_payload)
    preview_ctx = responses[9]["result"]["structuredContent"]
    assert "action_surface" in preview_ctx
    assert "scope_mapping" in preview_ctx
    intake_payload = responses[10]["result"]["structuredContent"]
    assert intake_payload["data_card"]["schema"] == "popper.data-card/v1"


def test_mcp_security_boundaries_traversal_symlinks_holdout_and_blocked_tools(tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    project, run_dir, _study_id = _seed_study_with_intake(allowed, confirm=False)
    # Also create an outside study to test cross-root escape
    out_proj, out_run, _ = _seed_study_with_intake(outside, confirm=False)
    assert out_proj.exists()

    server = PopperMCPServer([allowed])

    # 1. Path traversal outside allowed_roots rejected (-32602)
    for bad_path in (str(out_run), "../outside/research", str(outside / "project")):
        resp = _rpc(server, 1, "tools/call", {"name": "popper.study_status", "arguments": {"run_dir": bad_path}})
        assert resp["error"]["code"] == -32602

    # 2. Crafted research.json with manifest["project"] outside allowed_roots rejected (-32602)
    crafted_run = allowed / "crafted_run"
    crafted_run.mkdir()
    (crafted_run / "research.sqlite").write_bytes((run_dir / "research.sqlite").read_bytes())
    crafted_manifest = read_json(run_dir / "research.json")
    crafted_manifest["project"] = str(out_proj)
    write_json(crafted_run / "research.json", crafted_manifest)
    resp_crafted = _rpc(server, 2, "tools/call", {"name": "popper.study_status", "arguments": {"run_dir": str(crafted_run)}})
    assert resp_crafted["error"]["code"] == -32602

    # 3. Symlinked data-card.json / adapter-registry.json rejected (-32602)
    card_path = project / ".popper-intake" / "data-card.json"
    reg_path = project / ".popper-intake" / "adapter-registry.json"
    reg_path.write_text("[]\n", encoding="utf-8")

    orig_is_symlink = Path.is_symlink

    def fake_symlink(self: Path) -> bool:
        if self.name in {"data-card.json", "adapter-registry.json"}:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_symlink)
    resp_sym = _rpc(server, 3, "tools/call", {"name": "popper.intake_inspect", "arguments": {"project_dir": str(project)}})
    assert resp_sym["error"]["code"] == -32602
    resp_res_sym = _rpc(server, 4, "resources/read", {"uri": "popper://intake/project/data-card"})
    assert resp_res_sym["error"]["code"] == -32602
    monkeypatch.setattr(Path, "is_symlink", orig_is_symlink)

    # 4. Blocked confirmation / judgment / status mutation tools fail closed (-32601)
    for blocked in (
        "confirm",
        "confirm_signed",
        "popper.confirm",
        "record_judgment",
        "set_hypothesis_status",
    ):
        resp_blk = _rpc(server, 5, "tools/call", {"name": blocked, "arguments": {"run_dir": str(run_dir)}})
        assert resp_blk["error"]["code"] == -32601

    # 5. Holdout-seal / oracle-private access rejected (-32602)
    resp_seal = _rpc(
        server,
        6,
        "tools/call",
        {"name": "popper.verify_proof_bundle", "arguments": {"bundle_path": str(project / ".popper-intake" / "holdout-seal.json")}},
    )
    assert resp_seal["error"]["code"] == -32602
    resp_oracle = _rpc(
        server,
        7,
        "tools/call",
        {"name": "popper.compile_proof_bundle", "arguments": {"run_dir": str(run_dir), "out_path": str(allowed / "holdout-seal.json")}},
    )
    assert resp_oracle["error"]["code"] == -32602
    resp_uri = _rpc(server, 8, "resources/read", {"uri": "popper://intake/project/holdout-seal"})
    assert resp_uri["error"]["code"] == -32602


def test_mcp_propose_hypothesis_create_design_locking_idempotency_and_bundle_roundtrip(tmp_path):
    ws = tmp_path / "mcp_cmd_ws"
    ws.mkdir()
    _project, run_dir, study_id = _seed_study_with_intake(ws, confirm=False)
    server = PopperMCPServer([ws])

    status_resp = _rpc(server, 1, "tools/call", {"name": "popper.study_status", "arguments": {"run_dir": str(run_dir)}})
    v0 = status_resp["result"]["structuredContent"]["state"]["state_version"]

    # Stale expected_version rejected (-32602)
    hyp_args = {
        "run_dir": str(run_dir),
        "study_id": study_id,
        "expected_version": v0 + 99,
        "idempotency_key": "hyp-key-1",
        "mechanism": "Higher-order integrator reduces truncation error",
        "applicability": "Explicit step refinement grid",
        "predictions": ["Observed order > 3.5"],
        "falsification": ["Observed order <= 2.0"],
        "alternatives": ["Adaptive step control"],
    }
    stale_resp = _rpc(server, 2, "tools/call", {"name": "popper.propose_hypothesis", "arguments": hyp_args})
    assert stale_resp["error"]["code"] == -32602

    # Valid propose_hypothesis succeeds
    hyp_args["expected_version"] = v0
    created_hyp = _rpc(server, 3, "tools/call", {"name": "popper.propose_hypothesis", "arguments": hyp_args})
    assert "error" not in created_hyp
    hyp_res = created_hyp["result"]["structuredContent"]
    assert hyp_res["operation"] == "create_hypothesis"
    assert hyp_res["entity"]["kind"] == "hypothesis"
    hyp_id = hyp_res["entity"]["id"]
    v1 = hyp_res["state_version"]
    assert v1 == v0 + 1

    # Idempotent replay with same key & payload returns exact cached result without version bump
    replayed_hyp = _rpc(server, 4, "tools/call", {"name": "popper.propose_hypothesis", "arguments": hyp_args})
    assert replayed_hyp["result"]["structuredContent"] == hyp_res
    after_replay = _rpc(server, 41, "tools/call", {"name": "popper.study_status", "arguments": {"run_dir": str(run_dir)}})
    assert after_replay["result"]["structuredContent"]["state"]["state_version"] == v1

    # Idempotency conflict with same key & different payload fails closed
    conflict_args = {**hyp_args, "mechanism": "Different mechanism"}
    conflict_resp = _rpc(server, 5, "tools/call", {"name": "popper.propose_hypothesis", "arguments": conflict_args})
    assert conflict_resp["error"]["code"] == -32602

    # create_design produces execution_ready=False draft
    design_args = {
        "run_dir": str(run_dir),
        "study_id": study_id,
        "expected_version": v1,
        "idempotency_key": "des-key-1",
        "hypothesis_id": hyp_id,
        "expected_hypothesis_version": 1,
        "interventions": ["rk4"],
        "control": "euler",
        "baseline": "euler",
        "metric": "convergence_order",
        "scorer_id": "ode-eval",
        "metric_direction": "max",
        "analysis_unit": "independent_run",
        "splits": ["dev"],
        "repeat_values": [10, 11, 12],
        "min_meaningful_effect": 0.5,
    }
    created_des = _rpc(server, 6, "tools/call", {"name": "popper.create_design", "arguments": design_args})
    assert "error" not in created_des
    des_res = created_des["result"]["structuredContent"]
    assert des_res["operation"] == "create_design"
    assert des_res["status"] == "draft"
    assert des_res["execution_ready"] is False

    # Compile and verify Proof Bundle via MCP tools
    out_zip = ws / "mcp-bundle.zip"
    compiled = _rpc(
        server,
        7,
        "tools/call",
        {"name": "popper.compile_proof_bundle", "arguments": {"run_dir": str(run_dir), "out_path": str(out_zip)}},
    )
    assert "error" not in compiled
    assert compiled["result"]["structuredContent"]["study_outcome"] == "abstained"

    verified = _rpc(
        server,
        8,
        "tools/call",
        {"name": "popper.verify_proof_bundle", "arguments": {"bundle_path": str(out_zip)}},
    )
    assert "error" not in verified
    v_res = verified["result"]["structuredContent"]
    assert v_res["ok"] is True
    assert v_res["study_outcome"] == "abstained"
    assert v_res["holdout_labels_excluded"] is True


# ---------------------------------------------------------------------------
# CLI end-to-end smoke: bundle export/verify, attach, and mcp
# ---------------------------------------------------------------------------

def test_cli_bundle_attach_and_mcp_smoke(tmp_path):
    # 1. CLI popper attach (plan + apply)
    attach_ws = tmp_path / "cli_attach"
    attach_ws.mkdir()
    (attach_ws / "data.csv").write_text(
        "a,label\n1,0\n2,1\n3,0\n4,1\n5,0\n6,1\n7,0\n8,1\n",
        encoding="utf-8",
    )
    with contextlib.redirect_stdout(io.StringIO()) as out1:
        rc1 = cli_main(["attach", str(attach_ws)])
    assert rc1 == 0
    assert json.loads(out1.getvalue())["status"] == "plan_only"

    with contextlib.redirect_stdout(io.StringIO()) as out2:
        rc2 = cli_main([
            "attach", str(attach_ws), "--apply", "--data", "data.csv", "--target", "label",
        ])
    assert rc2 == 0
    assert json.loads(out2.getvalue())["status"] == "attached"
    assert (attach_ws / ".popper-intake" / "holdout-seal.json").is_file()

    # 2. CLI popper research bundle export & verify (valid -> 0, tampered -> != 0)
    study_ws = tmp_path / "cli_study"
    study_ws.mkdir()
    _project, run_dir, _study_id = _seed_study_with_intake(study_ws, confirm=True)
    bundle_zip = tmp_path / "cli-bundle.zip"
    with contextlib.redirect_stdout(io.StringIO()) as out_exp:
        rc_exp = cli_main(["research", "bundle", "export", str(run_dir), str(bundle_zip)])
    assert rc_exp == 0
    assert json.loads(out_exp.getvalue())["status"] == "compiled"

    with contextlib.redirect_stdout(io.StringIO()) as out_ver:
        rc_ver = cli_main(["research", "bundle", "verify", str(bundle_zip)])
    assert rc_ver == 0
    assert json.loads(out_ver.getvalue())["ok"] is True

    tampered_zip = tmp_path / "cli-tampered.zip"
    with zipfile.ZipFile(bundle_zip, "r") as src, zipfile.ZipFile(tampered_zip, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            dst.writestr(info.filename, src.read(info.filename))
        dst.writestr("evil.txt", b"tampered")
    with contextlib.redirect_stdout(io.StringIO()) as out_bad:
        rc_bad = cli_main(["research", "bundle", "verify", str(tampered_zip)])
    assert rc_bad != 0
    assert json.loads(out_bad.getvalue())["ok"] is False

    # 3. CLI popper mcp over real stdio subprocess: exit 0 on EOF, strictly JSON-RPC on stdout
    proc = subprocess.run(
        [sys.executable, "-m", "popper", "mcp", "--root", str(study_ws)],
        input=(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n"
        ),
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    stdout_lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(stdout_lines) == 2
    parsed = [json.loads(line) for line in stdout_lines]
    assert parsed[0]["id"] == 1 and parsed[0]["result"]["serverInfo"]["name"] == "popper-mcp"
    assert parsed[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}
