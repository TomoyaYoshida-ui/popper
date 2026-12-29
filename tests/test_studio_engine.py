"""End-to-end tests for Popper Desktop Live Research Studio Engine (SSE + Approval + Model Config)."""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time
import urllib.error
import urllib.request

import pytest

from popper.core import initialize, write_json
from popper.server import Workstation


def _init_project(project: Path) -> Path:
    project.mkdir(parents=True, exist_ok=True)
    (project / "model.py").write_text("print('ok')\n", encoding="utf-8")
    write_json(project / "train.json", [{"id": "t1", "x": 1.0, "y": 1.0}])
    write_json(project / "dev.json", [{"id": "d1", "x": 2.0, "y": 4.0}])
    write_json(project / "test.json", [{"id": "e1", "x": 3.0, "y": 9.0}])
    write_json(
        project / "experiment.json",
        {
            "name": "studio-engine-test",
            "objective": "Test Popper Desktop Studio Engine",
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


def _req(base: str, path: str, *, method: str = "GET", token: str | None = None, body: dict | None = None):
    headers = {"Origin": base}
    if token:
        headers["X-Popper-Token"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status, json.load(resp)


def test_studio_config_never_echoes_secret_and_auth_guards(tmp_path):
    project = _init_project(tmp_path / "proj")
    server = Workstation(("127.0.0.1", 0), project, trusted_local=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        _, sess = _req(base, "/api/session")
        token = sess["token"]

        # Unauthenticated requests -> 403
        with pytest.raises(urllib.error.HTTPError) as err:
            _req(base, "/api/v1/studio/config")
        assert err.value.code == 403

        # Set config with secret key -> never echoed in response
        secret = "sk-popper-super-secret-value-999"
        status, cfg_res = _req(
            base,
            "/api/v1/studio/config",
            method="POST",
            token=token,
            body={"base_url": "https://api.example.com/v1", "model": "qwen-plus", "api_key": secret},
        )
        assert status == 200
        assert secret not in json.dumps(cfg_res)
        assert cfg_res["data"]["api_key_configured"] is True
        assert cfg_res["data"]["mode"] == "llm_connected"

        # Clear key -> returns to local_deterministic
        _, cleared = _req(
            base,
            "/api/v1/studio/config",
            method="POST",
            token=token,
            body={"clear_api_key": True},
        )
        assert cleared["data"]["api_key_configured"] is False
        assert cleared["data"]["mode"] == "local_deterministic"

        # Test probe without key returns structured ok=False
        _, probe = _req(base, "/api/v1/studio/config/test", method="POST", token=token, body={})
        assert probe["data"]["ok"] is False
        assert "latency_ms" in probe["data"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_studio_henon_heiles_live_sse_approval_and_real_artifacts(tmp_path):
    project = _init_project(tmp_path / "proj_hh")
    server = Workstation(("127.0.0.1", 0), project, trusted_local=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        _, sess = _req(base, "/api/session")
        token = sess["token"]

        # 1. Start real Hénon–Heiles live research session
        status, created = _req(
            base,
            "/api/v1/studio/sessions",
            method="POST",
            token=token,
            body={"preset": "henon_heiles", "prompt": "验证 Hénon–Heiles 辛结构守恒机理"},
        )
        assert status == 201
        sid = created["data"]["session"]["session_id"]

        # 2. Wait for inline approval gate
        deadline = time.monotonic() + 20
        snap = None
        while time.monotonic() < deadline:
            _, snap_res = _req(base, f"/api/v1/studio/sessions/{sid}", token=token)
            snap = snap_res["data"]
            if snap["session"]["status"] == "awaiting_approval":
                break
            time.sleep(0.15)
        assert snap is not None and snap["session"]["status"] == "awaiting_approval"
        assert snap["artifacts"]["literature"] is not None
        assert snap["artifacts"]["charter"] is not None

        # 3. Connect SSE stream in background thread using ?token= query param
        sse_events: list[dict] = []

        def _consume_sse():
            url = f"{base}/api/v1/studio/sessions/{sid}/stream?token={token}"
            with urllib.request.urlopen(url, timeout=45) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if line.startswith("data: "):
                        sse_events.append(json.loads(line[6:]))

        sse_thread = threading.Thread(target=_consume_sse, daemon=True)
        sse_thread.start()
        time.sleep(0.2)

        # 4. Approve inline Pre-Registration Charter
        st_app, app_res = _req(
            base,
            f"/api/v1/studio/sessions/{sid}/approve",
            method="POST",
            token=token,
            body={"approved": True, "note": "Approved for dev verification"},
        )
        assert st_app == 200 and app_res["data"]["approved"] is True

        # 5. Wait for SSE stream to receive session_completed and close cleanly
        sse_thread.join(timeout=45)
        assert not sse_thread.is_alive(), "SSE stream did not close on session_completed"
        event_types = [e["type"] for e in sse_events]
        assert "literature_ready" in event_types
        assert "approval_required" in event_types
        assert "approval_resolved" in event_types
        assert "swarm_envelope" in event_types
        assert "experiment_ready" in event_types
        assert "mechanism_ready" in event_types
        assert "paper_ready" in event_types
        assert "session_completed" in event_types

        # 6. Verify final snapshot contains REAL physics metrics, chart series, diff, mechanism & verified paper
        _, final_res = _req(base, f"/api/v1/studio/sessions/{sid}", token=token)
        final = final_res["data"]
        assert final["session"]["status"] == "completed"
        assert final["session"]["confirmation_unlocked"] is False
        exp = final["artifacts"]["experiment"]
        assert exp["benchmark_receipt"]["passed"] is True
        assert exp["conservation_receipt"]["passed"] is True
        assert [s["id"] for s in exp["chart_series"]] == ["energy_drift", "liouville_and_control"]
        assert exp["chart_series"][0]["scale"] == "log"
        assert exp["chart_series"][1]["negative_control"]["euler_diverged"] is True
        assert "symplectic_splitting.py" in exp["diff"]

        # Verify literature_ready top-level counts are populated accurately (never 0/0/0)
        lit = final["artifacts"]["literature"]
        assert lit["paper_count"] == 5
        assert lit["claim_count"] == 7
        assert lit["contradiction_count"] == 2
        assert lit["gap_count"] >= 2

        # Verify all 6 mechanism test results have distinct, specific descriptions
        mech_results = final["artifacts"]["mechanism"]["results"]
        assert len(mech_results) == 6
        assert len({r["notes"] for r in mech_results}) == 6
        assert final["artifacts"]["mechanism"]["verdict"]["mechanism_status"] == (
            "mechanistically_corroborated_within_tested_interventions"
        )
        assert final["artifacts"]["paper"]["verification"]["ok"] is True
        assert final["artifacts"]["paper"]["peer_review"]["decision"] == "accept_verified"

        # 7. Follow-up interactive actions: verify_paper, peer_review, grounded ask
        _, m_ver = _req(
            base, f"/api/v1/studio/sessions/{sid}/message",
            method="POST", token=token, body={"action": "verify_paper"},
        )
        assert m_ver["data"]["data"]["ok"] is True

        _, m_rev = _req(
            base, f"/api/v1/studio/sessions/{sid}/message",
            method="POST", token=token, body={"action": "peer_review"},
        )
        assert m_rev["data"]["data"]["ok"] is True

        _, m_ask = _req(
            base, f"/api/v1/studio/sessions/{sid}/message",
            method="POST", token=token, body={"action": "ask", "text": "混沌轨道能量漂移降低了多少？"},
        )
        assert m_ask["data"]["data"]["ok"] is True
        assert "混沌轨道" in m_ask["data"]["data"]["text"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_studio_rejection_stops_cleanly_and_blocks_forbidden_repo_path(tmp_path):
    project = _init_project(tmp_path / "proj_rej")
    server = Workstation(("127.0.0.1", 0), project, trusted_local=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        _, sess = _req(base, "/api/session")
        token = sess["token"]

        # Reject forbidden repo_path containing holdout
        bad_dir = tmp_path / "holdout_dir"
        bad_dir.mkdir()
        with pytest.raises(urllib.error.HTTPError) as err:
            _req(
                base,
                "/api/v1/studio/sessions",
                method="POST",
                token=token,
                body={"preset": "local_repo", "prompt": "test", "repo_path": str(bad_dir)},
            )
        assert err.value.code == 400

        # Start custom session and reject at approval gate -> stops cleanly without executing
        _, created = _req(
            base,
            "/api/v1/studio/sessions",
            method="POST",
            token=token,
            body={"preset": "custom", "prompt": "Test rejection gate"},
        )
        sid = created["data"]["session"]["session_id"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            _, snap = _req(base, f"/api/v1/studio/sessions/{sid}", token=token)
            if snap["data"]["session"]["status"] == "awaiting_approval":
                break
            time.sleep(0.1)
        _req(
            base,
            f"/api/v1/studio/sessions/{sid}/approve",
            method="POST",
            token=token,
            body={"approved": False, "note": "Need stronger baseline first"},
        )
        deadline = time.monotonic() + 10
        final = None
        while time.monotonic() < deadline:
            _, snap = _req(base, f"/api/v1/studio/sessions/{sid}", token=token)
            final = snap["data"]
            if final["session"]["status"] == "completed":
                break
            time.sleep(0.1)
        assert final is not None and final["session"]["status"] == "completed"
        assert final["artifacts"]["swarm"] is None
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
