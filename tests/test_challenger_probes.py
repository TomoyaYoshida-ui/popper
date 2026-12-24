"""Adversarial Gate 2 Challenger probes and regression tests across M1, M2, and M3."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import shutil
import sqlite3
import threading
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from popper.capabilities import extra_available
from popper.core import ProtocolError, canonical, digest, initialize, read_json, write_json
from popper.eventlog import GENESIS_HASH
from popper.mcp_server import PopperMCPServer
from popper.model_budget import ModelRequestBudget
from popper.request_lifecycle import RequestFailure
from popper.research.attach import attach_workspace
from popper.research.controller import ResearchController
from popper.research.intake import intake
from popper.research.proof_bundle import (
    _contains_forbidden_keys,
    compile_proof_bundle,
    verify_proof_bundle,
)
from popper.server import Workstation
from popper.transport.pydantic_planner import PydanticPlannerClient
from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project


SECRET_KEY = "TOP_SECRET_API_KEY"
SECRET_VAL = "sk-123"


class _ScriptedRawSSEHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.bodies.append(request)
        idx = min(len(self.server.bodies) - 1, len(self.server.scripts) - 1)
        script = self.server.scripts[idx]
        if script.get("status"):
            body = json.dumps({"error": {"message": f"{SECRET_KEY}={SECRET_VAL}", "type": "provider_error"}}).encode()
            self.send_response(script["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            base = {
                "id": f"chatcmpl-probe-{idx}",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "local-model",
            }
            if "text" in script:
                text_body = script["text"]
                frames = [
                    {
                        "choices": [{
                            "index": 0,
                            "delta": {"role": "assistant", "content": text_body},
                            "finish_reason": None,
                        }],
                    },
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": script.get("finish_reason", "stop")}]},
                    {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}},
                ]
            else:
                raw_args = script["raw_arguments"] if "raw_arguments" in script else canonical(script["payload"])
                mid = len(raw_args) // 2
                frames = [
                    {
                        "choices": [{
                            "index": 0,
                            "delta": {
                                "role": "assistant",
                                "tool_calls": [{
                                    "index": 0,
                                    "id": f"call-probe-{idx}",
                                    "type": "function",
                                    "function": {"name": script["tool"], "arguments": raw_args[:mid]},
                                }],
                            },
                            "finish_reason": None,
                        }],
                    },
                    {
                        "choices": [{
                            "index": 0,
                            "delta": {
                                "tool_calls": [{
                                    "index": 0,
                                    "function": {"arguments": raw_args[mid:]},
                                }],
                            },
                            "finish_reason": None,
                        }],
                    },
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": script.get("finish_reason", "tool_calls")}]},
                    {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}},
                ]
            for frame in frames:
                self.wfile.write(("data: " + json.dumps({**base, **frame}) + "\n\n").encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


@pytest.fixture
def sse_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ScriptedRawSSEHandler)
    server.daemon_threads = True
    server.bodies = []
    server.scripts = []
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.025), daemon=True)
    thread.start()
    server.url = f"http://127.0.0.1:{server.server_port}/v1"
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


@pytest.fixture
def budget(tmp_path):
    ledger = ModelRequestBudget(
        tmp_path / "model-calls.sqlite",
        global_tokens=500000,
        global_calls=50,
        scope="challenger-probe",
        scope_tokens=500000,
        scope_calls=50,
    )
    yield ledger
    ledger.close()


def _make_client(sse_server, budget, tmp_path):
    return PydanticPlannerClient(
        sse_server.url,
        "local-model",
        api_key="synthetic-placeholder",
        request_budget=budget,
        diagnostics_dir=tmp_path / "diagnostics",
    )


def _quadratic_controller(tmp_path, name="quad"):
    source = Path(__file__).resolve().parents[1] / "examples" / "quadratic"
    project = tmp_path / f"{name}_project"
    shutil.copytree(source, project, ignore=shutil.ignore_patterns(".popper", "__pycache__"))
    initialize(project)
    run_dir = tmp_path / f"{name}_research"
    ResearchController.initialize(project, run_dir, budget_cap=6)
    return ResearchController(run_dir)


def _assert_no_secrets_in_text(text: str):
    assert SECRET_KEY not in text
    assert SECRET_VAL not in text


# ===========================================================================
# M1 Probes: Action-Space & Secret Redaction
# ===========================================================================

@pytest.mark.skipif(not extra_available("ml"), reason="ml extra required")
@pytest.mark.parametrize("bad_payload", [
    {
        "action": {"kind": "stop_planning", "rationale": "r", "evidence_refs": []},
        "assessment": None,
        SECRET_KEY: SECRET_VAL,
    },
    {
        "action": {"kind": "stop_planning", "rationale": "r", "evidence_refs": [], SECRET_KEY: SECRET_VAL},
        "assessment": None,
    },
    {
        "rationale": "r",
        "evidence_refs": [],
        SECRET_KEY: SECRET_VAL,
    },
    {
        "action": {"kind": "stop_planning", "rationale": "r", "evidence_refs": SECRET_VAL},
        "assessment": None,
    },
    {
        "action": {"kind": "execute_candidate", "candidate_id": SECRET_VAL, "rationale": "r", "evidence_refs": []},
        "assessment": None,
    },
])
def test_m1_sse_secret_redaction_and_contract_probes(sse_server, budget, tmp_path, bad_payload):
    ctrl = _quadratic_controller(tmp_path, "sse_probe")
    try:
        runtime = ctrl.planning_runtime(session_id="sse-probe", max_experiments=2)
        clean_stop = {"action": {"kind": "stop_planning", "rationale": "clean", "evidence_refs": []}, "assessment": None}
        sse_server.scripts = [
            {"tool": "stop_planning", "payload": bad_payload},
            {"tool": "stop_planning", "payload": clean_stop},
        ]
        client = _make_client(sse_server, budget, tmp_path)
        res = runtime.run(client, trusted_local=True)
        assert res["planner"] == {"status": "stopped", "reason": "agent_stop"}
        assert res["integrity"]["ok"] is True

        tool_msgs = [m["content"] for m in sse_server.bodies[1]["messages"] if m["role"] == "tool"]
        assert len(tool_msgs) == 1
        _assert_no_secrets_in_text(tool_msgs[0])

        rejected = runtime.records("model_response_rejected")
        assert len(rejected) == 1
        _assert_no_secrets_in_text(json.dumps(rejected[0]["body"]))
        assert len(runtime.records("model_response_received")) == 2
        assert len(runtime.records("model_output_accepted")) == 1
    finally:
        ctrl.close()


@pytest.mark.skipif(not extra_available("ml"), reason="ml extra required")
def test_m1_sse_secret_in_assessment_never_leaks_on_rejection(sse_server, budget, tmp_path):
    ctrl = _quadratic_controller(tmp_path, "sse_assess")
    try:
        runtime = ctrl.planning_runtime(session_id="sse-assess", max_experiments=2)
        payload = {
            "action": {"kind": "stop_planning", "rationale": "clean", "evidence_refs": []},
            "assessment": {SECRET_KEY: SECRET_VAL},
        }
        sse_server.scripts = [{"tool": "stop_planning", "payload": payload}]
        res = runtime.run(_make_client(sse_server, budget, tmp_path), trusted_local=True)
        assert res["planner"] == {"status": "stopped", "reason": "agent_stop"}
        assert res["assessment_rejections"] == 1
        rejected_assess = runtime.records("assessment_rejected")
        assert len(rejected_assess) == 1
        _assert_no_secrets_in_text(json.dumps(rejected_assess[0]["body"]))
    finally:
        ctrl.close()


@pytest.mark.skipif(not extra_available("ml"), reason="ml extra required")
@pytest.mark.parametrize("raw_args", [
    f"not json at all {SECRET_KEY}={SECRET_VAL}",
    f'{{"action":{{"kind":"stop_planning","{SECRET_KEY}":"{SECRET_VAL}"',
])
def test_m1_sse_non_json_and_truncated_arguments_redact_secrets_and_persist_both_rejections(
    sse_server, budget, tmp_path, raw_args
):
    """Regression probe: invalid/truncated SSE tool JSON must not echo raw input secrets or drop attempt-1 rejection."""
    ctrl = _quadratic_controller(tmp_path, "sse_badjson")
    try:
        runtime = ctrl.planning_runtime(session_id="sse-badjson", max_experiments=2)
        sse_server.scripts = [
            {"tool": "stop_planning", "raw_arguments": raw_args},
            {"tool": "stop_planning", "raw_arguments": raw_args},
        ]
        res = runtime.run(_make_client(sse_server, budget, tmp_path), trusted_local=True)
        assert res["planner"] == {"status": "failed", "reason": "action_contract_rejected"}
        assert res["integrity"]["ok"] is True
        assert len(runtime.records("model_response_received")) == 2
        rejected = runtime.records("model_response_rejected")
        assert len(rejected) == 2
        for rec in rejected:
            _assert_no_secrets_in_text(json.dumps(rec["body"]))
        tool_msgs = [m["content"] for m in sse_server.bodies[1]["messages"] if m["role"] == "tool"]
        assert tool_msgs
        for msg in tool_msgs:
            _assert_no_secrets_in_text(msg)
    finally:
        ctrl.close()


@pytest.mark.skipif(not extra_available("ml"), reason="ml extra required")
def test_m1_sse_duplicate_json_keys_rejected(sse_server, budget, tmp_path):
    """Regression probe: duplicate JSON keys in SSE tool arguments must be rejected (not silently overwritten)."""
    ctrl = _quadratic_controller(tmp_path, "sse_dup")
    try:
        runtime = ctrl.planning_runtime(session_id="sse-dup", max_experiments=2)
        dup_json = '{"action":{"kind":"stop_planning","rationale":"first","rationale":"second","evidence_refs":[]},"assessment":null}'
        sse_server.scripts = [
            {"tool": "stop_planning", "raw_arguments": dup_json},
            {"tool": "stop_planning", "raw_arguments": dup_json},
        ]
        res = runtime.run(_make_client(sse_server, budget, tmp_path), trusted_local=True)
        assert res["planner"] == {"status": "failed", "reason": "action_contract_rejected"}
    finally:
        ctrl.close()


@pytest.mark.skipif(not extra_available("ml"), reason="ml extra required")
@pytest.mark.parametrize("tool_name,raw_args", [
    ("stop_planning", json.dumps({"action": None, "__raw_json_error__": [{"path": SECRET_KEY, "rule": SECRET_VAL}]})),
    ("stop_planning", json.dumps({"action": None, "__raw_json_error__": f"{SECRET_KEY}={SECRET_VAL}"})),
    ("stop_planning", "[1, 2]"),
    ("stop_planning", "null"),
    ("unregistered_tool", f"not json {SECRET_KEY}={SECRET_VAL}"),
])
def test_m1_sse_raw_json_error_spoofing_and_non_dict_json_edge_cases(
    sse_server, budget, tmp_path, tool_name, raw_args
):
    """Regression probe: spoofed __raw_json_error__, non-dict JSON, and unregistered non-JSON must not leak secrets."""
    sse_server.scripts = [
        {"tool": tool_name, "raw_arguments": raw_args},
        {"tool": tool_name, "raw_arguments": raw_args},
    ]
    client = _make_client(sse_server, budget, tmp_path)
    events: list[dict[str, Any]] = []
    ctx = {
        "candidates": [{"hypothesis_id": "H1", "version": 1, "executed": False}],
        "raw_evidence": [],
        "remaining_experiments": 1,
    }
    with pytest.raises(ProtocolError) as caught:
        client.decide(ctx, validate_action=lambda _a: None, on_event=events.append, logical_request_id="raw-err-edge")
    assert getattr(caught.value, "category", None) == "action_contract_rejected"
    _assert_no_secrets_in_text(str(caught.value))
    _assert_no_secrets_in_text(json.dumps(getattr(caught.value, "details", None)))
    for ev in events:
        if ev.get("kind") == "model_response_rejected":
            _assert_no_secrets_in_text(json.dumps(ev))
    if len(sse_server.bodies) >= 2:
        tool_msgs = [m["content"] for m in sse_server.bodies[1]["messages"] if m["role"] == "tool"]
        for msg in tool_msgs:
            _assert_no_secrets_in_text(msg)


@pytest.mark.parametrize("bad_payload", [
    f"not-json-{SECRET_KEY}-{SECRET_VAL}",
    {"action": f'{{"kind":"stop_planning","{SECRET_KEY}":"{SECRET_VAL}"'},
    {"action": '{"kind":"stop_planning","rationale":"a","rationale":"b","evidence_refs":[]}', "assessment": None},
    {"action": {"kind": "stop_planning", "rationale": "r", "evidence_refs": SECRET_VAL}, "assessment": None},
    {"action": {"kind": "stop_planning", "rationale": "r", "evidence_refs": [], SECRET_KEY: SECRET_VAL}, "assessment": None},
    {"action": {"kind": "stop_planning", "rationale": "r", "evidence_refs": []}, "assessment": None, SECRET_KEY: SECRET_VAL},
])
def test_m1_callable_secret_redaction_and_double_rejection(tmp_path, bad_payload):
    ctrl = _quadratic_controller(tmp_path, "call_probe")
    try:
        runtime = ctrl.planning_runtime(session_id="call-probe", max_experiments=2)
        requests_seen: list[Any] = []

        def client(_prompt, request, **_kwargs):
            requests_seen.append(request)
            return bad_payload

        res = runtime.run(client, trusted_local=True)
        assert res["planner"] == {"status": "failed", "reason": "action_contract_rejected"}
        assert res["integrity"]["ok"] is True
        assert len(requests_seen) == 2
        _assert_no_secrets_in_text(json.dumps(requests_seen[1]["validation_errors"]))
        assert len(runtime.records("model_response_received")) == 2
        rejected = runtime.records("model_response_rejected")
        assert len(rejected) == 2
        for rec in rejected:
            _assert_no_secrets_in_text(json.dumps(rec["body"]))
        assert not runtime.records("model_output_accepted")
    finally:
        ctrl.close()


def test_m1_callable_attempt2_pre_return_request_failure(tmp_path):
    ctrl = _quadratic_controller(tmp_path, "call_prefail2")
    try:
        runtime = ctrl.planning_runtime(session_id="call-prefail2", max_experiments=2)
        calls = {"n": 0}

        def client(_prompt, _request, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"action": {"kind": "stop_planning", "candidate_id": "H-1", "rationale": "r", "evidence_refs": []}}
            err = RequestFailure("connection reset on retry")
            err.category = "connection_failure"
            raise err

        res = runtime.run(client, trusted_local=True)
        assert res["planner"] == {"status": "failed", "reason": "connection_failure"}
        assert res["integrity"]["ok"] is True
        assert len(runtime.records("model_response_received")) == 1
        assert len(runtime.records("model_response_rejected")) == 1
    finally:
        ctrl.close()


# ===========================================================================
# M2 Probes: Proof Bundle Adversarial & Reference-Differential
# ===========================================================================

def _seed_intake_ode_study(root: Path):
    project = root / "project"
    run_dir = root / "research"
    copy_registered_project(EXAMPLES / "ode-convergence", project)
    raw_csv = project / "observations.csv"
    lines = [
        "step_size,order_est,label",
        "0.1,1.0,0",
        "0.05,2.0,1",
        "0.025,4.0,1",
        "0.0125,4.0,1",
        "0.2,1.0,0",
        "0.15,2.0,1",
        "0.08,4.0,1",
        "0.04,4.0,1",
        "0.3,1.0,0",
        "0.25,2.0,1",
    ]
    raw_csv.write_text("\n".join(lines) + "\n", encoding="utf-8")
    intake(
        project,
        raw="observations.csv",
        split_strategy="random",
        seed=7,
        source_note="ode-probe",
        target_column="label",
        train_ratio="0.600000",
        dev_ratio="0.200000",
        holdout_ratio="0.200000",
    )
    initialize(project)
    ResearchController.initialize(project, run_dir)
    controller = ResearchController(run_dir)
    try:
        controller.run(trusted_local=True, max_steps=2)
        final = controller.confirm(trusted_local=True)
    finally:
        controller.close()
    return project, run_dir, final


def _recompute_bundle_manifest_hashes(entries: dict[str, bytes]) -> None:
    manifest = json.loads(entries["proof-bundle.json"].decode("utf-8"))
    for rel in list(manifest["files"].keys()):
        if rel in entries:
            manifest["files"][rel] = hashlib.sha256(entries[rel]).hexdigest()
    body = {k: v for k, v in manifest.items() if k != "bundle_sha256"}
    manifest["bundle_sha256"] = digest(body)
    entries["proof-bundle.json"] = (canonical(manifest) + "\n").encode("utf-8")


def _mutate_zip_with_manifest_rehash(src_zip: Path, dst_zip: Path, mutator) -> None:
    entries: dict[str, bytes] = {}
    with zipfile.ZipFile(src_zip, "r") as zf:
        for info in zf.infolist():
            entries[info.filename] = zf.read(info.filename)
    mutator(entries)
    _recompute_bundle_manifest_hashes(entries)
    with zipfile.ZipFile(dst_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _recompute_sqlite_hash_chain(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT seq, kind, entity_id, event_type, payload, writer FROM events ORDER BY seq").fetchall()
        prev = GENESIS_HASH
        for seq, kind, entity_id, event_type, payload_raw, writer in rows:
            ev_hash = digest({
                "kind": kind,
                "entity_id": entity_id,
                "event_type": event_type,
                "payload": json.loads(payload_raw),
                "writer": writer,
                "previous": prev,
            })
            conn.execute("UPDATE events SET previous_hash = ?, hash = ? WHERE seq = ?", (prev, ev_hash, seq))
            prev = ev_hash
        last_seq = rows[-1][0] if rows else 0
        conn.execute("INSERT OR REPLACE INTO store_meta(key, value) VALUES ('chain_head', ?)", (json.dumps([last_seq, prev]),))
        conn.commit()
    finally:
        conn.close()


def test_m2_subtle_sqlite_and_artifact_tampering(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _project, run_dir, _final = _seed_intake_ode_study(ws)
    clean_zip = tmp_path / "clean.zip"
    compile_proof_bundle(run_dir, clean_zip, format="zip")

    # 1. Modify snapshots without events (even with rehashed proof-bundle.json)
    def tamper_snapshot_only(entries):
        db = tmp_path / "t1.sqlite"
        db.write_bytes(entries["research/research.sqlite"])
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE snapshots SET status='tampered' WHERE kind='hypothesis'")
        conn.commit()
        conn.close()
        entries["research/research.sqlite"] = db.read_bytes()

    b1 = tmp_path / "b1.zip"
    _mutate_zip_with_manifest_rehash(clean_zip, b1, tamper_snapshot_only)
    assert verify_proof_bundle(b1)["ok"] is False

    # 2. Modify events AND recompute hash chain + chain_head WITHOUT updating snapshots (snapshot-event mismatch)
    def tamper_event_rechain_no_snapshot(entries):
        db = tmp_path / "t2.sqlite"
        db.write_bytes(entries["research/research.sqlite"])
        conn = sqlite3.connect(str(db))
        row = conn.execute("SELECT seq, payload FROM events WHERE kind='hypothesis' AND event_type='created' LIMIT 1").fetchone()
        p = json.loads(row[1])
        p["mechanism"] = "Tampered mechanism in event only"
        conn.execute("UPDATE events SET payload=? WHERE seq=?", (canonical(p), row[0]))
        conn.commit()
        conn.close()
        _recompute_sqlite_hash_chain(db)
        entries["research/research.sqlite"] = db.read_bytes()

    b2 = tmp_path / "b2.zip"
    _mutate_zip_with_manifest_rehash(clean_zip, b2, tamper_event_rechain_no_snapshot)
    assert verify_proof_bundle(b2)["ok"] is False

    # 3. Modify compiled_sentence without changing sentence_sha256
    def tamper_sentence_only(entries):
        doc = json.loads(entries["claims/compiled-claims.json"].decode("utf-8"))
        doc["claims"][0]["compiled_sentence"] = "Tampered sentence keeping old sha"
        entries["claims/compiled-claims.json"] = (canonical(doc) + "\n").encode("utf-8")

    b3 = tmp_path / "b3.zip"
    _mutate_zip_with_manifest_rehash(clean_zip, b3, tamper_sentence_only)
    assert verify_proof_bundle(b3)["ok"] is False

    # 4. Modify sentence_sha256 without changing compiled_sentence
    def tamper_sentence_sha_only(entries):
        doc = json.loads(entries["claims/compiled-claims.json"].decode("utf-8"))
        doc["claims"][0]["sentence_sha256"] = "0" * 64
        entries["claims/compiled-claims.json"] = (canonical(doc) + "\n").encode("utf-8")

    b4 = tmp_path / "b4.zip"
    _mutate_zip_with_manifest_rehash(clean_zip, b4, tamper_sentence_sha_only)
    assert verify_proof_bundle(b4)["ok"] is False

    # 5. Modify observation.value in BOTH events & snapshots + rechain sqlite (vs bundled evaluation artifact)
    def tamper_obs_value_vs_artifact(entries):
        db = tmp_path / "t5.sqlite"
        db.write_bytes(entries["research/research.sqlite"])
        conn = sqlite3.connect(str(db))
        row = conn.execute("SELECT seq, entity_id, payload FROM events WHERE kind='observation' AND event_type='created' LIMIT 1").fetchone()
        p = json.loads(row[2])
        p["value"] = 999.123
        conn.execute("UPDATE events SET payload=? WHERE seq=?", (canonical(p), row[0]))
        conn.execute("UPDATE snapshots SET payload=? WHERE kind='observation' AND entity_id=?", (canonical(p), row[1]))
        conn.commit()
        conn.close()
        _recompute_sqlite_hash_chain(db)
        entries["research/research.sqlite"] = db.read_bytes()

    b5 = tmp_path / "b5.zip"
    _mutate_zip_with_manifest_rehash(clean_zip, b5, tamper_obs_value_vs_artifact)
    assert verify_proof_bundle(b5)["ok"] is False

    # 6. Modify CodeRevision python file even with rehashed proof-bundle.json
    def tamper_rev_py(entries):
        code_key = next(k for k in entries if k.startswith("revisions/") and "/code/" in k)
        entries[code_key] = entries[code_key] + b"\n# subtle tamper\n"

    b6 = tmp_path / "b6.zip"
    _mutate_zip_with_manifest_rehash(clean_zip, b6, tamper_rev_py)
    assert verify_proof_bundle(b6)["ok"] is False


def test_m2_dir_format_symlink_and_extra_file(tmp_path, monkeypatch):
    ws = tmp_path / "ws_dir"
    ws.mkdir()
    _project, run_dir, _ = _seed_intake_ode_study(ws)
    bundle_dir = tmp_path / "bundle_dir"
    compile_proof_bundle(run_dir, bundle_dir, format="dir")
    assert verify_proof_bundle(bundle_dir)["ok"] is True

    dir_extra = tmp_path / "bundle_dir_extra"
    shutil.copytree(bundle_dir, dir_extra)
    (dir_extra / "unmanifested.txt").write_text("sneaky", encoding="utf-8")
    assert verify_proof_bundle(dir_extra)["ok"] is False

    dir_sym = tmp_path / "bundle_dir_sym"
    shutil.copytree(bundle_dir, dir_sym)
    target = tmp_path / "outside.txt"
    target.write_text("outside", encoding="utf-8")
    link = dir_sym / "sneaky_link.txt"
    try:
        os.symlink(target, link)
    except OSError:
        link.write_text("placeholder", encoding="utf-8")
        orig_is_symlink = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda self: True if self.name == "sneaky_link.txt" else orig_is_symlink(self))
    assert verify_proof_bundle(dir_sym)["ok"] is False


def test_m2_http_verify_empty_and_invalid_zip_bytes(tmp_path):
    ws = tmp_path / "ws_http"
    ws.mkdir()
    project, run_dir, _ = _seed_intake_ode_study(ws)
    server = Workstation(("127.0.0.1", 0), project, research_runs=[run_dir], trusted_local=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(f"{base}/api/session", timeout=5) as resp:
            token = json.load(resp)["token"]
        verify_url = f"{base}/api/v1/research/proof-bundle/verify"

        for bad_body in (
            {"schema_version": "1.0", "bundle_b64": ""},
            {"schema_version": "1.0", "bundle_b64": base64.b64encode(b"").decode("ascii")},
            {"schema_version": "1.0", "bundle_b64": "not!valid!b64"},
        ):
            req = urllib.request.Request(
                verify_url,
                data=json.dumps(bad_body).encode("utf-8"),
                headers={"X-Popper-Token": token, "Content-Type": "application/json"},
            )
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(req, timeout=5)
            assert err.value.code == 400

        req_bad_zip = urllib.request.Request(
            verify_url,
            data=json.dumps({
                "schema_version": "1.0",
                "bundle_b64": base64.b64encode(b"definitely-not-a-zip-archive").decode("ascii"),
            }).encode("utf-8"),
            headers={"X-Popper-Token": token, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req_bad_zip, timeout=5) as resp:
            assert resp.status == 200
            body = json.load(resp)["data"]
            assert body["ok"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_m2_zero_holdout_labels_in_compiled_bundle(tmp_path):
    ws = tmp_path / "ws_holdout"
    ws.mkdir()
    project = ws / "project"
    run_dir = ws / "research"
    copy_registered_project(EXAMPLES / "ode-convergence", project)
    sentinel = "999999"
    csv_lines = [
        "step_size,order_est,label",
        "0.01,1.0,0",
        "0.02,2.0,1",
        "0.03,4.0,1",
        "0.04,4.0,1",
        "0.05,1.0,0",
        "0.06,2.0,1",
        "0.07,4.0,1",
        "0.08,4.0,1",
        f"0.09,1.0,{sentinel}",
        f"0.10,2.0,{sentinel}",
    ]
    (project / "observations.csv").write_text("\n".join(csv_lines) + "\n", encoding="utf-8")
    intake(
        project,
        raw="observations.csv",
        split_strategy="temporal",
        column="step_size",
        seed=7,
        source_note="ode-probe",
        target_column="label",
        train_ratio="0.600000",
        dev_ratio="0.200000",
        holdout_ratio="0.200000",
    )
    initialize(project)
    ResearchController.initialize(project, run_dir)
    controller = ResearchController(run_dir)
    try:
        controller.run(trusted_local=True, max_steps=2)
        controller.confirm(trusted_local=True)
    finally:
        controller.close()

    seal = read_json(project / ".popper-intake" / "holdout-seal.json")
    assert len(seal["holdout_rows"]) == 2
    assert all(row["values"]["label"] == 999999 for row in seal["holdout_rows"])

    bundle_zip = tmp_path / "holdout_check.zip"
    compile_proof_bundle(run_dir, bundle_zip, format="zip")
    with zipfile.ZipFile(bundle_zip, "r") as zf:
        for name in zf.namelist():
            assert "holdout-seal" not in name.casefold()
            assert "oracle-private" not in name.casefold()
            raw = zf.read(name)
            assert sentinel.encode("utf-8") not in raw, f"Holdout sentinel leaked in {name}"
            if name.endswith(".json"):
                parsed = json.loads(raw.decode("utf-8"))
                assert _contains_forbidden_keys(parsed) is None


# ===========================================================================
# M3 Probes: MCP & Attach Adversarial
# ===========================================================================

def test_m3_mcp_concurrent_and_sequential_propose_hypothesis(tmp_path):
    ws2 = tmp_path / "mcp_active"
    ws2.mkdir()
    proj2 = ws2 / "project"
    run2 = ws2 / "research"
    copy_registered_project(EXAMPLES / "ode-convergence", proj2)
    initialize(proj2)
    ResearchController.initialize(proj2, run2)
    study_id = read_json(run2 / "research.json")["study_id"]

    server = PopperMCPServer([ws2])
    v0 = server.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "popper.study_status", "arguments": {"run_dir": str(run2)}},
    })["result"]["structuredContent"]["state"]["state_version"]

    base_args = {
        "run_dir": str(run2),
        "study_id": study_id,
        "expected_version": v0,
        "mechanism": "Concurrent hypothesis mechanism",
        "applicability": "Explicit ODE grid",
        "predictions": ["Order >= 3.5"],
        "falsification": ["Order < 2.0"],
        "alternatives": ["Implicit step"],
    }

    barrier = threading.Barrier(2)

    def call_with_key(idx: int):
        barrier.wait(timeout=5)
        return server.handle_message({
            "jsonrpc": "2.0", "id": idx, "method": "tools/call",
            "params": {
                "name": "popper.propose_hypothesis",
                "arguments": {**base_args, "idempotency_key": f"conc-diff-{idx:02d}"},
            },
        })

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(call_with_key, [1, 2]))
    successes = [r for r in results if "result" in r]
    errors = [r for r in results if "error" in r]
    assert len(successes) == 1
    assert len(errors) == 1
    assert errors[0]["error"]["code"] == -32602
    v1 = successes[0]["result"]["structuredContent"]["state_version"]
    assert v1 == v0 + 1

    barrier2 = threading.Barrier(2)
    same_args = {**base_args, "expected_version": v1, "idempotency_key": "conc-same-01"}

    def call_same(idx: int):
        barrier2.wait(timeout=5)
        return server.handle_message({
            "jsonrpc": "2.0", "id": idx, "method": "tools/call",
            "params": {"name": "popper.propose_hypothesis", "arguments": same_args},
        })

    with ThreadPoolExecutor(max_workers=2) as pool:
        same_results = list(pool.map(call_same, [3, 4]))
    assert all("result" in r for r in same_results)
    assert same_results[0]["result"]["structuredContent"] == same_results[1]["result"]["structuredContent"]

    ctrl = ResearchController(run2)
    try:
        assert ctrl.store.verify()["ok"] is True
    finally:
        ctrl.close()


def test_m3_mcp_traversal_tricks_and_url_encoded_uri(tmp_path):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    _proj, run_dir, study_id = _seed_intake_ode_study(allowed)
    _out_proj, _out_run, _ = _seed_intake_ode_study(outside)
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    (secret_dir / ".popper-intake").mkdir()
    write_json(secret_dir / ".popper-intake" / "data-card.json", {"secret": True})

    server = PopperMCPServer([allowed])

    crafted_rel = allowed / "crafted_rel"
    crafted_rel.mkdir()
    (crafted_rel / "research.sqlite").write_bytes((run_dir / "research.sqlite").read_bytes())
    m_rel = read_json(run_dir / "research.json")
    m_rel["project"] = "../outside/project"
    write_json(crafted_rel / "research.json", m_rel)
    resp_rel = server.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "popper.study_status", "arguments": {"run_dir": str(crafted_rel)}},
    })
    assert resp_rel["error"]["code"] == -32602

    for bad_uri in (
        "popper://intake/..%2Fsecret/data-card",
        "popper://intake/..%2F..%2Fsecret/data-card",
        "popper://intake/%2e%2e/data-card",
        "popper://intake/..%5Csecret/data-card",
        f"popper://study/{study_id}/../../secret",
        "popper://study/..%2Fsecret/status",
    ):
        resp_uri = server.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "resources/read",
            "params": {"uri": bad_uri},
        })
        assert resp_uri["error"]["code"] == -32602, f"URI should fail: {bad_uri}"


def test_m3_attach_malformed_and_ambiguous_workspaces(tmp_path):
    with pytest.raises(ProtocolError):
        attach_workspace(tmp_path / "does_not_exist")
    f = tmp_path / "not_a_dir.txt"
    f.write_text("hi", encoding="utf-8")
    with pytest.raises(ProtocolError):
        attach_workspace(f)

    ws_bad_exp = tmp_path / "bad_exp"
    ws_bad_exp.mkdir()
    (ws_bad_exp / "experiment.json").write_text("{not valid json", encoding="utf-8")
    with pytest.raises((ProtocolError, ValueError)):
        attach_workspace(ws_bad_exp, apply=True)
    assert not (ws_bad_exp / ".popper-attach.json").exists()
    assert not (ws_bad_exp / ".popper" / "state.db").exists()

    ws_bad_reg = tmp_path / "bad_reg"
    (ws_bad_reg / ".popper-intake").mkdir(parents=True)
    (ws_bad_reg / ".popper-intake" / "adapter-registry.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ProtocolError):
        attach_workspace(ws_bad_reg, apply=False)

    ws_bad_data = tmp_path / "bad_data"
    ws_bad_data.mkdir()
    with pytest.raises(ProtocolError):
        attach_workspace(ws_bad_data, apply=True, data="missing.csv")
    assert not (ws_bad_data / ".popper-intake").exists()

    (ws_bad_data / "empty.csv").write_text("", encoding="utf-8")
    with pytest.raises(ProtocolError):
        attach_workspace(ws_bad_data, apply=True, data="empty.csv")

    ws_ambig = tmp_path / "ambig"
    ws_ambig.mkdir()
    (ws_ambig / "a.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    (ws_ambig / "b.csv").write_text("x,y\n3,4\n", encoding="utf-8")
    res = attach_workspace(ws_ambig, apply=True)
    assert res["status"] == "attached"
    assert len(res["detected"]["datasets"]) == 2
    assert res["intake_result"] is None
    assert not (ws_ambig / ".popper-intake").exists()


@pytest.mark.skipif(not extra_available("ml"), reason="ml extra required")
@pytest.mark.parametrize("case_name,scripts,expected_status,expected_rej_attempts", [
    (
        "proto_then_text",
        [
            {"tool": "stop_planning", "payload": {"action": {"kind": "stop_planning", "candidate_id": "H-1", "rationale": "r", "evidence_refs": []}}},
            {"text": f"plain text retry {SECRET_KEY}={SECRET_VAL}"},
        ],
        "failed",
        [1, 2],
    ),
    (
        "text_then_text",
        [
            {"text": f"plain text 1 {SECRET_KEY}={SECRET_VAL}"},
            {"text": f"plain text 2 {SECRET_KEY}={SECRET_VAL}"},
        ],
        "failed",
        [1, 2],
    ),
    (
        "text_then_clean_stop",
        [
            {"text": f"plain text 1 {SECRET_KEY}={SECRET_VAL}"},
            {"tool": "stop_planning", "payload": {"action": {"kind": "stop_planning", "rationale": "clean", "evidence_refs": []}}},
        ],
        "stopped",
        [1],
    ),
])
def test_m1_sse_unexpected_model_behavior_receipt_persistence(
    sse_server, budget, tmp_path, case_name, scripts, expected_status, expected_rej_attempts
):
    """Probe: UnexpectedModelBehavior (plain text / no tool call) must persist model_response_rejected for every rejected attempt."""
    ctrl = _quadratic_controller(tmp_path, f"umb_{case_name}")
    try:
        runtime = ctrl.planning_runtime(session_id=f"umb-{case_name}", max_experiments=2)
        sse_server.scripts = scripts
        res = runtime.run(_make_client(sse_server, budget, tmp_path), trusted_local=True)
        assert res["planner"]["status"] == expected_status
        assert res["integrity"]["ok"] is True
        assert [r["body"]["attempt_index"] for r in runtime.records("model_response_received")] == [1, 2]
        rejected = runtime.records("model_response_rejected")
        assert [r["body"]["attempt_index"] for r in rejected] == expected_rej_attempts
        for rec in rejected:
            _assert_no_secrets_in_text(json.dumps(rec["body"]))
            assert rec["body"]["correction_attempt"] is (rec["body"]["attempt_index"] > 1)
    finally:
        ctrl.close()


def test_m1_revise_hypothesis_contract_validation(tmp_path):
    ctrl = _quadratic_controller(tmp_path, "rev_contract")
    try:
        runtime = ctrl.planning_runtime(session_id="rev-contract", max_experiments=2)
        h1, h2 = ctrl.manifest["candidate_hypothesis_ids"][:2]
        r1 = runtime.apply_proposal(
            {"action": {"kind": "execute_candidate", "candidate_id": h1, "rationale": "run", "evidence_refs": []}, "assessment": None},
            step=0,
            trusted_local=True,
        )
        obs1 = r1["observation_id"]
        ctx = runtime.context()

        # 1. Empty evidence_refs rejected
        with pytest.raises(ProtocolError) as e_empty_refs:
            runtime._validate_action(
                runtime._parse_proposal_action(
                    {"kind": "revise_hypothesis", "hypothesis_id": h2, "mechanism": "m", "applicability": "dev", "predictions": ["p"], "rationale": "r", "evidence_refs": []},
                    ctx,
                ),
                ctx,
            )
        assert e_empty_refs.value.details == [{"path": "action.evidence_refs", "rule": "evidence_required"}]

        # 2. Unknown evidence_ref rejected
        with pytest.raises(ProtocolError) as e_unk:
            runtime._validate_action(
                runtime._parse_proposal_action(
                    {"kind": "revise_hypothesis", "hypothesis_id": h2, "mechanism": "m", "applicability": "dev", "predictions": ["p"], "rationale": "r", "evidence_refs": ["OBS-UNKNOWN"]},
                    ctx,
                ),
                ctx,
            )
        assert e_unk.value.details == [{"path": "action.evidence_refs", "rule": "unknown_evidence"}]

        # 3. Already-executed hypothesis rejected
        with pytest.raises(ProtocolError) as e_exec:
            runtime._validate_action(
                runtime._parse_proposal_action(
                    {"kind": "revise_hypothesis", "hypothesis_id": h1, "mechanism": "m", "applicability": "dev", "predictions": ["p"], "rationale": "r", "evidence_refs": [obs1]},
                    ctx,
                ),
                ctx,
            )
        assert e_exec.value.details == [{"path": "action.hypothesis_id", "rule": "unexecuted_registered_candidate"}]

        # 4. Forbidden candidate_id / empty predictions / secret extra key rejected without secret leak
        for bad_action in (
            {"kind": "revise_hypothesis", "hypothesis_id": h2, "candidate_id": h2, "mechanism": "m", "applicability": "dev", "predictions": ["p"], "rationale": "r", "evidence_refs": [obs1]},
            {"kind": "revise_hypothesis", "hypothesis_id": h2, "mechanism": "m", "applicability": "dev", "predictions": [], "rationale": "r", "evidence_refs": [obs1]},
            {"kind": "revise_hypothesis", "hypothesis_id": h2, "mechanism": "m", "applicability": "dev", "predictions": ["p"], "rationale": "r", "evidence_refs": [obs1], SECRET_KEY: SECRET_VAL},
        ):
            with pytest.raises(ProtocolError) as exc:
                runtime._parse_proposal_action(bad_action, ctx)
            _assert_no_secrets_in_text(str(exc.value))
            _assert_no_secrets_in_text(json.dumps(getattr(exc.value, "details", None)))
    finally:
        ctrl.close()


def test_m2_http_verify_size_and_signature_guards(tmp_path):
    ws = tmp_path / "ws_http_guards"
    ws.mkdir()
    project, run_dir, _ = _seed_intake_ode_study(ws)
    bundle_zip = tmp_path / "unsigned_http.zip"
    compile_proof_bundle(run_dir, bundle_zip, format="zip")
    zip_bytes = bundle_zip.read_bytes()

    server = Workstation(("127.0.0.1", 0), project, research_runs=[run_dir], trusted_local=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(f"{base}/api/session", timeout=5) as resp:
            token = json.load(resp)["token"]
        verify_url = f"{base}/api/v1/research/proof-bundle/verify"

        # require_signature=True on unsigned bundle -> 200 ok=False
        req_sig = urllib.request.Request(
            verify_url,
            data=json.dumps({
                "schema_version": "1.0",
                "bundle_b64": base64.b64encode(zip_bytes).decode("ascii"),
                "require_signature": True,
            }).encode("utf-8"),
            headers={"X-Popper-Token": token, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req_sig, timeout=5) as resp:
            assert json.load(resp)["data"]["ok"] is False

        # Empty body (Content-Length: 0) -> 400
        req_empty = urllib.request.Request(
            verify_url,
            data=b"",
            headers={"X-Popper-Token": token, "Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as err_empty:
            urllib.request.urlopen(req_empty, timeout=5)
        assert err_empty.value.code == 400

        # Oversized Content-Length > 16 MiB -> 400 (or early socket close before reading body)
        req_big = urllib.request.Request(
            verify_url,
            data=b"{}",
            headers={
                "X-Popper-Token": token,
                "Content-Type": "application/json",
                "Content-Length": str(16 * 1024 * 1024 + 1),
            },
        )
        try:
            urllib.request.urlopen(req_big, timeout=5)
            raise AssertionError("Oversized Content-Length should be rejected")
        except urllib.error.HTTPError as err_big:
            assert err_big.code == 400
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

        # Unknown field in JSON envelope -> 400
        req_extra = urllib.request.Request(
            verify_url,
            data=json.dumps({
                "schema_version": "1.0",
                "bundle_b64": base64.b64encode(zip_bytes).decode("ascii"),
                "unexpected": True,
            }).encode("utf-8"),
            headers={"X-Popper-Token": token, "Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as err_extra:
            urllib.request.urlopen(req_extra, timeout=5)
        assert err_extra.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_m3_attach_ratios_temporal_and_no_overwrite_guards(tmp_path):
    ws = tmp_path / "attach_guards"
    ws.mkdir()
    (ws / "t.csv").write_text(
        "step,x,label\n1,0.1,0\n2,0.2,1\n3,0.3,0\n4,0.4,1\n"
        "5,0.5,0\n6,0.6,1\n7,0.7,0\n8,0.8,1\n",
        encoding="utf-8",
    )
    for bad_ratio in (True, float("nan"), -0.1, "0.1234567", 0):
        with pytest.raises(ProtocolError):
            attach_workspace(ws, apply=True, data="t.csv", train_ratio=bad_ratio)

    res = attach_workspace(
        ws,
        apply=True,
        data="t.csv",
        split_strategy="temporal",
        split_column="step",
        train_ratio="0.600000",
        dev_ratio="0.2",
        holdout_ratio="0.2",
    )
    assert res["status"] == "attached"
    assert (ws / ".popper-intake" / "holdout-seal.json").is_file()

    # Re-applying without data on an already-initialized project must not overwrite state.db
    ws_exp = tmp_path / "attach_existing_db"
    copy_registered_project(EXAMPLES / "ode-convergence", ws_exp)
    initialize(ws_exp)
    db_before = (ws_exp / ".popper" / "state.db").read_bytes()
    res_exp = attach_workspace(ws_exp, apply=True)
    assert res_exp["experiment_initialized"] is True
    assert res_exp["experiment_initialized_now"] is False
    assert (ws_exp / ".popper" / "state.db").read_bytes() == db_before


@pytest.mark.skipif(not extra_available("ml"), reason="ml extra required")
@pytest.mark.parametrize("bad_kind", [["stop_planning"], {"bad": 1}])
def test_m1_unhashable_action_kind_sse_and_callable(sse_server, budget, tmp_path, bad_kind):
    """Regression probe: unhashable action.kind (list/dict) must not raise TypeError in SSE or callable path."""
    clean_stop = {"action": {"kind": "stop_planning", "rationale": "clean", "evidence_refs": []}, "assessment": None}
    wrapped_bad = {"action": {"kind": bad_kind, "rationale": "r", "evidence_refs": []}, "assessment": None}
    flat_bad = {"kind": bad_kind, "rationale": "r", "evidence_refs": []}

    # 1. SSE wrapped double-failure -> action_contract_rejected + 2 received + 2 rejected
    ctrl_sse_fail = _quadratic_controller(tmp_path, f"unhash_sse_fail_{type(bad_kind).__name__}")
    try:
        rt = ctrl_sse_fail.planning_runtime(session_id="unhash-sse-fail", max_experiments=2)
        sse_server.bodies.clear()
        sse_server.scripts = [
            {"tool": "stop_planning", "payload": wrapped_bad},
            {"tool": "stop_planning", "payload": wrapped_bad},
        ]
        res = rt.run(_make_client(sse_server, budget, tmp_path), trusted_local=True)
        assert res["planner"] == {"status": "failed", "reason": "action_contract_rejected"}
        assert res["integrity"]["ok"] is True
        assert [r["body"]["attempt_index"] for r in rt.records("model_response_received")] == [1, 2]
        assert [r["body"]["attempt_index"] for r in rt.records("model_response_rejected")] == [1, 2]
    finally:
        ctrl_sse_fail.close()

    # 2. SSE flat tool args -> bounded 2nd-attempt repair succeeds
    ctrl_sse_rep = _quadratic_controller(tmp_path, f"unhash_sse_rep_{type(bad_kind).__name__}")
    try:
        rt = ctrl_sse_rep.planning_runtime(session_id="unhash-sse-rep", max_experiments=2)
        sse_server.bodies.clear()
        sse_server.scripts = [
            {"tool": "stop_planning", "payload": flat_bad},
            {"tool": "stop_planning", "payload": clean_stop},
        ]
        res = rt.run(_make_client(sse_server, budget, tmp_path), trusted_local=True)
        assert res["planner"] == {"status": "stopped", "reason": "agent_stop"}
        assert res["integrity"]["ok"] is True
        assert len(rt.records("model_response_received")) == 2
        assert len(rt.records("model_response_rejected")) == 1
        assert len(rt.records("model_output_accepted")) == 1
    finally:
        ctrl_sse_rep.close()

    # 3. Plain-callable double-failure & bounded 2nd-attempt repair
    ctrl_call_fail = _quadratic_controller(tmp_path, f"unhash_call_fail_{type(bad_kind).__name__}")
    try:
        rt = ctrl_call_fail.planning_runtime(session_id="unhash-call-fail", max_experiments=2)
        res = rt.run(lambda *_a, **_kw: wrapped_bad, trusted_local=True)
        assert res["planner"] == {"status": "failed", "reason": "action_contract_rejected"}
        assert res["integrity"]["ok"] is True
        assert [r["body"]["attempt_index"] for r in rt.records("model_response_received")] == [1, 2]
        assert [r["body"]["attempt_index"] for r in rt.records("model_response_rejected")] == [1, 2]
    finally:
        ctrl_call_fail.close()

    ctrl_call_rep = _quadratic_controller(tmp_path, f"unhash_call_rep_{type(bad_kind).__name__}")
    try:
        rt = ctrl_call_rep.planning_runtime(session_id="unhash-call-rep", max_experiments=2)
        replies = iter([wrapped_bad, clean_stop])
        res = rt.run(lambda *_a, **_kw: next(replies), trusted_local=True)
        assert res["planner"] == {"status": "stopped", "reason": "agent_stop"}
        assert res["integrity"]["ok"] is True
        assert len(rt.records("model_response_received")) == 2
        assert len(rt.records("model_response_rejected")) == 1
        assert len(rt.records("model_output_accepted")) == 1
    finally:
        ctrl_call_rep.close()


@pytest.mark.parametrize("member_name", [
    "research/research.json",
    "intake/data-card.json",
    "project/experiment.json",
    "intake/intake-commitments.json",
])
def test_m2_type_confused_bundle_json_members_fail_closed(tmp_path, member_name):
    """Regression probe: JSON list [] in object-typed bundle members (with rehashed manifest) must return ok=False without AttributeError."""
    ws = tmp_path / "ws_type_confused"
    ws.mkdir()
    _project, run_dir, _ = _seed_intake_ode_study(ws)
    clean_zip = tmp_path / "clean.zip"
    compile_proof_bundle(run_dir, clean_zip, format="zip")

    bad_zip = tmp_path / "type_confused.zip"
    _mutate_zip_with_manifest_rehash(
        clean_zip,
        bad_zip,
        lambda entries: entries.__setitem__(member_name, b"[]\n"),
    )
    res = verify_proof_bundle(bad_zip)
    assert isinstance(res, dict)
    assert res["ok"] is False
