"""Gate 2 adversarial & boundary regression probes for Milestone M6."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

from popper.core import canonical, digest, file_hash, initialize, read_json, write_json
from popper.research.adaptive_contract import AdaptiveTaskContract
from popper.research.adaptive_protocol import parse_action
from popper.research.adaptive_runtime import AdaptiveResearchRuntime
from popper.research.controller import ResearchController
from popper.research.contracts import Hypothesis
from popper.research.diagnostics import record_failure_diagnostic
from popper.research.evidence_binding import compile_live_evidence
from popper.research.manuscript_gate import GATE_FAILED, validate_manuscript_writing
from popper.research.proof_bundle import compile_proof_bundle, verify_proof_bundle
from popper.research.readout import read_research_state
from popper.research.store import ResearchStore
from popper.research.workbench_drafts import compile_live_draft_preview
from popper.server import Workstation
from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project
import subprocess

_V2_SOURCE = """import argparse, json
p = argparse.ArgumentParser()
for name in ('train', 'input', 'output', 'config', 'seed'):
    p.add_argument('--' + name, required=True)
a = p.parse_args()
rows = json.load(open(a.input))
json.dump([{'id': r['id'], 'prediction': PRED} for r in rows], open(a.output, 'w'))
"""


def _v2_executor(command, workspace, env, stdout, stderr, spec):
    subprocess.run(command, cwd=workspace, env=env, stdout=stdout, stderr=stderr, check=True)


def _seed_valid_v2_study(tmp_path: Path) -> tuple[Path, Path, str, str, float]:
    paths, groups = {}, {}
    for split, offset in [("train", 0), ("dev", 100), ("confirmation", 200)]:
        rows = [
            {"id": str(i), "features": [float(i + 1)], "y": float(i + 1)}
            for i in range(offset, offset + 40)
        ]
        for row in rows:
            groups[row["id"]] = digest([float(row["features"][0])])
        paths[split] = tmp_path / f"{split}.json"
        write_json(paths[split], rows)
    contract = AdaptiveTaskContract(
        task_id="challenger-v2",
        objective="Predict target",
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
    run_dir = tmp_path / "run"
    rt = AdaptiveResearchRuntime(
        run_dir,
        contract,
        paths,
        _V2_SOURCE.replace("PRED", "0.0"),
        profile="evidence_driven",
        executor=_v2_executor,
    )
    try:
        rt.apply(
            parse_action({
                "kind": "propose_problem",
                "question": "Does feature improve MAE?",
                "motivation": "Test linear signal",
                "explanations": ["Signal", "Noise"],
                "discriminating_intervention": "Feature vs constant",
                "rationale": "Test",
                "evidence_refs": ["dataset-card"],
            }),
            "0",
        )
        rt.apply(
            parse_action({
                "kind": "run_experiment",
                "mechanism": "Linear signal",
                "intervention": "Linear predictor",
                "config": {},
                "source_code": _V2_SOURCE.replace("PRED", "r['features'][0]"),
                "rationale": "Evaluate",
            }),
            "1",
        )
        selected = rt.freeze_selection("ready")
        rt.confirm({rt.study_id: digest(selected)})
        claim_row = rt.store.list_with_ids("claim")[0]
        claim_id = claim_row["entity_id"]
        obs_id = claim_row["observation_refs"][1]
        obs_val = float(rt.store.get("observation", obs_id)["value"])
    finally:
        rt.close()
    return tmp_path, run_dir, claim_id, obs_id, obs_val


def _seed_concluded_ode_study(tmp_path: Path) -> tuple[Path, Path, str, str, str, float]:
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    copy_registered_project(EXAMPLES / "ode-convergence", project)
    initialize(project)
    ResearchController.initialize(project, run_dir)
    controller = ResearchController(run_dir)
    try:
        controller.run(trusted_local=True, max_steps=2)
        final = controller.confirm(trusted_local=True)
        study_id = read_json(run_dir / "research.json")["study_id"]
        claim_id = final["claims"][0]["claim_id"]
        obs_id = final["claims"][0]["observation_refs"][1]
    finally:
        controller.close()

    store = ResearchStore(run_dir / "research.sqlite", readonly=True)
    try:
        obs_val = float(store.get("observation", obs_id)["value"])
    finally:
        store.close()
    return project, run_dir, study_id, claim_id, obs_id, obs_val


@pytest.mark.parametrize(
    "forged_segment",
    [
        # Bare number in segment 1, valid bound claim in segment 2
        "Accuracy improved to 99.9%.",
        # Non-canonical [[claim:C001]] label in segment 1, valid bound claim in segment 2
        "[[claim:C001]]Accuracy improved to 99.9%[[/claim]].",
        # Literature citation [[ref:LIT-1]] paired with forged bare number in segment 1
        "Accuracy improved to 99.9% [[ref:LIT-1]].",
    ],
)
def test_cross_sentence_numeric_smuggling_is_rejected(tmp_path: Path, forged_segment: str):
    project, run_dir, claim_id, obs_id, obs_val = _seed_valid_v2_study(tmp_path)
    lit_dir = run_dir / "literature"
    lit_dir.mkdir(parents=True, exist_ok=True)
    write_json(
        lit_dir / "search-1.json",
        {"papers": [{"title": "Ref Paper", "source": "arxiv", "doi": "10.1000/1"}]},
    )
    from popper.research.literature_context import load_literature_hits

    lit_id = load_literature_hits(run_dir)[0]["id"]
    seg1 = forged_segment.replace("LIT-1", lit_id)
    prose = f"{seg1} Verified value [[claim:{claim_id}]]{obs_val:.6g}[[/claim]] ([[ev:{obs_id}]])."

    preview = compile_live_draft_preview(project, run_dir, prose)
    assert preview["global_liveness"] == "valid"
    assert preview["ok"] is False
    assert preview["status"] == GATE_FAILED
    assert preview["gate_result"]["passed"] is False
    assert any(
        p["type"] in {"数值与证据不一致", "缺标记", "缺上下文引用"}
        for p in preview["gate_result"]["problems"]
    )


def test_unicode_minus_sign_flip_is_rejected():
    claim_id = "clm_" + "a" * 26
    obs_id = "OBS-1"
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

    # Unicode minus U+2212 flips +0.42 to -0.42 and must NOT match +0.42.
    res = validate_manuscript_writing(
        f"MAE delta was [[claim:{claim_id}]]\u22120.42[[/claim]] ([[ev:{obs_id}]]).",
        known_ids=(claim_id, obs_id),
        authoritative_values=auth,
        liveness_by_id=liveness,
    )
    assert res["passed"] is False
    assert res["status"] == GATE_FAILED
    assert any(p["type"] == "数值与证据不一致" for p in res["problems"])


@pytest.mark.parametrize(
    "forged_body",
    [
        "Accuracy improved by [[claim:{claim_id}]]2025%[[/claim]] ([[ev:{obs_id}]]).",
        "MAE = [[claim:{claim_id}]]2000[[/claim]] ([[ev:{obs_id}]]).",
    ],
)
def test_year_mask_does_not_swallow_forged_percentage_or_metric_value(forged_body: str):
    claim_id = "clm_" + "a" * 26
    obs_id = "OBS-1"
    auth = {
        obs_id: {"kind": "observation", "values": [0.42], "unit": "ratio", "scope": "confirmation"},
        claim_id: {
            "kind": "claim",
            "values": [0.42],
            "unit": "ratio",
            "metric": "accuracy",
            "effect_type": "relative_accuracy_improvement",
            "scientific_status": "supported",
        },
    }
    liveness = {obs_id: "valid", claim_id: "valid"}
    res = validate_manuscript_writing(
        forged_body.format(claim_id=claim_id, obs_id=obs_id),
        known_ids=(claim_id, obs_id),
        authoritative_values=auth,
        liveness_by_id=liveness,
    )
    assert res["passed"] is False
    assert res["status"] == GATE_FAILED
    assert any(p["type"] == "数值与证据不一致" for p in res["problems"])


def test_qualitative_positive_claim_citing_invalidated_entity_is_rejected():
    claim_id = "clm_" + "a" * 26
    obs_id = "OBS-1"
    auth = {
        obs_id: {"kind": "observation", "values": [0.42], "unit": "mae", "scope": "confirmation"},
        claim_id: {
            "kind": "claim",
            "values": [0.42],
            "unit": "mae",
            "metric": "mae",
            "effect_type": "absolute_metric_difference",
            "scientific_status": "refuted",
        },
    }
    liveness = {obs_id: "invalidated_refuted", claim_id: "invalidated_refuted"}

    res = validate_manuscript_writing(
        f"Our method significantly outperformed the baseline ([[claim:{claim_id}]]).",
        known_ids=(claim_id, obs_id),
        authoritative_values=auth,
        liveness_by_id=liveness,
    )
    assert res["passed"] is False
    assert res["status"] == GATE_FAILED
    assert any(p["type"] == "引用已失效" for p in res["problems"])


def test_readout_blocks_holdout_traversal_and_bundle_v2_detects_1byte_tamper(tmp_path: Path):
    project, run_dir, study_id, _claim_id, obs_id, _obs_val = _seed_concluded_ode_study(tmp_path)
    write_json(project / "oracle-private.json", {"oracle_private": True, "test_labels": [1, 0]})
    write_json(project / "holdout-seal.json", {"seal_sha256": "deadbeef"})
    outside = tmp_path / "outside.json"
    write_json(outside, {"holdout_labels": [99], "value": 0.42})

    store = ResearchStore(run_dir / "research.sqlite")
    try:
        obs0 = store.get("observation", obs_id)
        orig_art = obs0["artifact_id"]
        orig_sha = obs0["artifact_sha256"]
        for bad_path in (
            project / "test.json",
            project / "oracle-private.json",
            project / "holdout-seal.json",
            outside,
        ):
            store._unsafe_conn.execute(
                "UPDATE snapshots SET payload = json_set(payload, '$.artifact_id', ?, '$.artifact_sha256', ?) "
                "WHERE kind='observation' AND entity_id=?",
                (str(bad_path), file_hash(bad_path), obs_id),
            )
            store._unsafe_conn.commit()
            state = read_research_state(run_dir)
            entry = state["evidence_sources"]["observations"][obs_id]
            assert entry["receipt_integrity_ok"] is False
            assert entry["receipt_preview"] is None
            assert "oracle_private" not in json.dumps(state)
            assert "holdout_labels" not in json.dumps(state)

        store._unsafe_conn.execute(
            "UPDATE snapshots SET payload = json_set(payload, '$.artifact_id', ?, '$.artifact_sha256', ?) "
            "WHERE kind='observation' AND entity_id=?",
            (orig_art, orig_sha, obs_id),
        )
        store._unsafe_conn.commit()
    finally:
        store.close()

    diag = record_failure_diagnostic(
        run_dir=run_dir,
        study_id=study_id,
        run_id="RUN-diag-probe",
        design_id="D-probe",
        hypothesis_id="H-cand-1",
        evaluator_id="convergence-order-v1",
        error_type="ProbeNote",
        stage="diagnostics",
        reason="Tail residual spike",
    )
    zip_v2 = tmp_path / "bundle_v2.zip"
    compile_proof_bundle(run_dir, zip_v2, format="zip", bundle_version="v2")
    assert verify_proof_bundle(zip_v2)["ok"] is True

    for member in (f"diagnostics/{diag['diag_id']}.json", "sidecars/evolution-sidecar.json"):
        tampered = tmp_path / f"tampered_{Path(member).name}.zip"
        with zipfile.ZipFile(zip_v2, "r") as src, zipfile.ZipFile(tampered, "w", zipfile.ZIP_DEFLATED) as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == member:
                    buf = bytearray(data)
                    buf[-2] = ord(" ") if buf[-2] != ord(" ") else ord("\t")
                    data = bytes(buf)
                dst.writestr(info.filename, data)
        res = verify_proof_bundle(tampered)
        assert res["ok"] is False


def test_http_compile_preview_and_ro_write_boundaries(tmp_path: Path):
    project, run_dir, study_id, claim_id, obs_id, obs_val = _seed_concluded_ode_study(tmp_path)
    server = Workstation(("127.0.0.1", 0), project, research_runs=[run_dir], trusted_local=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(f"{base}/api/session", timeout=5) as resp:
            token = json.load(resp)["token"]

        def post_raw(path: str, data_bytes: bytes, headers: dict[str, str]):
            req = urllib.request.Request(f"{base}{path}", method="POST", data=data_bytes, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as err:
                return err.code, err.read().decode("utf-8", errors="replace")

        before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
        ok_code, _ = post_raw(
            f"/api/v1/research/{study_id}/compile-preview",
            json.dumps({
                "schema_version": "1.0",
                "text": f"MAE [[claim:{claim_id}]]{obs_val:.6g}[[/claim]] ([[ev:{obs_id}]]).",
            }).encode("utf-8"),
            {"X-Popper-Token": token, "Content-Type": "application/json"},
        )
        assert ok_code == 200
        assert sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*")) == before

        prefix = b'{"schema_version": "1.0", "text": "'
        suffix = b'"}'
        over_64k = prefix + b"a" * (65537 - len(prefix) - len(suffix)) + suffix
        c_over, _ = post_raw(
            f"/api/v1/research/{study_id}/compile-preview",
            over_64k,
            {"X-Popper-Token": token, "Content-Type": "application/json"},
        )
        assert c_over == 400

        c_draft, _ = post_raw(
            f"/api/v1/research/{study_id}/bound-drafts",
            json.dumps({"schema_version": "1.0", "spec": {}}).encode("utf-8"),
            {"X-Popper-Token": token, "Content-Type": "application/json"},
        )
        assert c_draft == 403
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_liveness_v1_to_v2_hypothesis_revision_marks_v1_stale(tmp_path: Path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    copy_registered_project(EXAMPLES / "ode-convergence", project)
    initialize(project)
    ResearchController.initialize(project, run_dir)
    controller = ResearchController(run_dir)
    try:
        controller.run(trusted_local=True, max_steps=1)
        study_id = read_json(run_dir / "research.json")["study_id"]
    finally:
        controller.close()

    store = ResearchStore(run_dir / "research.sqlite")
    try:
        obs_list = store.list_with_ids("observation")
        designs = {d["entity_id"]: d for d in store.list_with_ids("design")}
        runs = {r["entity_id"]: r for r in store.list_with_ids("run")}
        cand_obs = [
            o for o in obs_list
            if "control" not in designs[runs[o["run_id"]]["design_id"]]["hypothesis_id"]
        ][0]
        hid = designs[runs[cand_obs["run_id"]]["design_id"]]["hypothesis_id"]
        h0 = store.get("hypothesis", hid)
        store.revise_hypothesis(
            Hypothesis(
                hid,
                study_id,
                2,
                1,
                "Revised mechanism v2",
                h0["applicability"],
                tuple(h0["predictions"]),
                tuple(h0["falsification"]),
                tuple(h0["alternatives"]),
            )
        )
    finally:
        store.close()

    live = compile_live_evidence(project, run_dir, draft_mode="in_progress_live")
    assert live["liveness_by_id"][cand_obs["entity_id"]] == "stale_superseded"
