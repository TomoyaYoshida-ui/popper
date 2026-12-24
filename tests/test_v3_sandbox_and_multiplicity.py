"""Adversarial probes, sandbox isolation, multiplicity abstention & Proof Bundle tests for M4-2 (v3)."""
from __future__ import annotations

import os
import random
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from popper import sandbox
from popper.capabilities import extra_available
from popper.core import ProtocolError, digest, file_hash, initialize, read_json, write_json
from popper.research.adaptive_sandbox import build_strict_v2_invocation, strict_executor_v2
from popper.research.controller import ResearchController
from popper.research.diagnostics import load_diagnostics
from popper.research.open_comparison import SCHEMA as OPEN_UNIT_V1_SCHEMA
from popper.research.project_adapter import project_adapter_for
from popper.research.proof_bundle import compile_proof_bundle, verify_proof_bundle
from popper.research.runtime_facade import OPEN_PLANNING_PROTOCOL
from popper.research.workers import JobSpec, LocalWorker

SPLIT_POLICY = {"schema": "dev-diag-select/v1", "diag_ratio": 0.5, "seed": 20261224}

BASE_MODEL = '''"""Scalar-x model for v3 sandbox and multiplicity tests."""
import argparse
import json
from pathlib import Path


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def predict_row(row, cfg):
    mode = cfg.get("mode", "zero")
    if mode == "zero":
        return 0.0
    if mode == "null_cand":
        return float(cfg.get("bias", 0.0))
    return 1.0 * row["x"]


def main():
    parser = argparse.ArgumentParser()
    for name in ("train", "input", "output", "config", "seed"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    cfg = load(args.config)
    rows = load(args.input)
    preds = [{"id": r["id"], "prediction": float(predict_row(r, cfg))} for r in rows]
    Path(args.output).write_text(json.dumps(preds, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
'''


def _build_v3_project(
    project: Path,
    *,
    budget: int = 4,
    min_improvement: float = 0.05,
    multiplicity_penalty: dict[str, Any] | None = None,
    null_study: bool = False,
    minimum_units: int = 16,
) -> dict[str, Any]:
    project.mkdir(parents=True, exist_ok=True)
    (project / "model.py").write_text(BASE_MODEL, encoding="utf-8")

    rng = random.Random(20261225)
    groups: dict[str, str] = {}
    proto_features: dict[str, list[float]] = {}

    def make_rows(split: str, count: int, prefixes: list[str]) -> list[dict[str, Any]]:
        rows = []
        for i in range(count):
            prefix = prefixes[i % len(prefixes)]
            rid = f"{prefix}-{split}-{i}"
            if null_study:
                # Pure null: y ~ +1.0 + small noise, x uninformative.
                # Baseline predicts 0.0 (MAE ~ 1.0). A small constant bias ~0.06
                # achieves ~6% relative improvement (> tau_0=0.05) but below tau_eff(M).
                x = rng.uniform(-1.0, 1.0)
                y = 1.0 + rng.gauss(0.0, 0.25)
            else:
                x = rng.uniform(-0.5, 0.5) if prefix == "diagnostic" else (2.0 + rng.uniform(0.2, 1.2)) * (1 if i % 2 == 0 else -1)
                y = 1.0 * x + 4.0 * (x ** 2) + rng.gauss(0.0, 0.02)
            rows.append({"id": rid, "x": x, "y": y})
            groups[rid] = rid
            if split == "dev":
                proto_features[rid] = [x, abs(x), x ** 2]
        return rows

    write_json(project / "train.json", make_rows("train", 24, ["fitting"]))
    write_json(project / "dev.json", make_rows("dev", 40, ["diagnostic", "transport"]))
    write_json(project / "test.json", make_rows("test", 24, ["confirmation"]))
    write_json(project / "oracle-private.json", {"generator": "v3-sandbox-secret"})

    baseline = {"mode": "zero"}
    if null_study:
        candidates = [{"mode": "null_cand", "bias": 0.06}] + [
            {"mode": "null_cand", "bias": round(0.01 * i, 3)} for i in range(1, max(1, budget))
        ]
    else:
        candidates = [{"mode": "linear_partial"}] + [
            {"mode": f"linear_alt_{i}"} for i in range(1, max(1, budget))
        ]

    hid_base = "H-control-" + digest(baseline)[:12]
    registered = {
        digest(baseline): {"config": baseline, "hypothesis_id": hid_base, "is_baseline": True}
    }
    predictions: dict[str, Any] = {}
    contrasts: dict[str, Any] = {}
    cand_ids = []
    for idx, cfg in enumerate(candidates):
        hid = "H-" + digest({"index": idx, "config": cfg})[:16]
        alt = f"H-equivalence-{idx}"
        cand_ids.append(hid)
        registered[digest(cfg)] = {"config": cfg, "hypothesis_id": hid, "is_baseline": False}
        predictions[hid] = {"operator": "gt", "threshold": min_improvement}
        predictions[alt] = {"operator": "between", "threshold": [-min_improvement, min_improvement]}
        contrasts[hid] = {"alternative_id": alt}

    protocol = {
        "schema": OPEN_UNIT_V1_SCHEMA,
        "metric": {"name": "mae", "direction": "min"},
        "effect": "relative_mae_improvement",
        "aggregation": "equal_analysis_unit_mean_mae",
        "unit": "ratio",
        "confidence": 0.95,
        "bootstrap_samples": 10000,
        "bootstrap_seed": 101,
        "minimum_units": minimum_units,
        "model_seed": 23,
        "groups": groups,
        "configurations": registered,
        "hypothesis_predictions": predictions,
        "hypothesis_contrasts": contrasts,
        "primary_dev_prefix": "transport-",
        "analysis_scopes": {"dev:slice:s7": "diagnostic-", "dev:slice:s9": "transport-"},
        "default_prediction": {"operator": "gt", "threshold": min_improvement},
        "selection_metric": "candidate_mae",
        "features": proto_features,
        "feature_schema": [
            {"index": 0, "name": "x"},
            {"index": 1, "name": "abs_x"},
            {"index": 2, "name": "x_sq"},
        ],
        "analysis_unit": {
            "kind": "observation",
            "definition": "One independently generated observation per frozen unit",
            "training_seeds_are_analysis_units": False,
        },
        "confirmation_policy": {
            "schema": "selected_by_registered_dev_metric/v1",
            "selection_metric": "candidate_mae",
            "direction": "min",
            "tie_break": "hypothesis_id",
        },
        "scope_schema": [
            {
                "scope_id": "dev",
                "label": "Combined development data",
                "role": "diagnostic",
                "split": "dev",
                "applicability": "Combined registered environments",
            },
            {
                "scope_id": "dev:slice:s7",
                "label": "Diagnostic environment A",
                "role": "diagnostic",
                "split": "dev",
                "applicability": "Diagnostic observations",
            },
            {
                "scope_id": "dev:slice:s9",
                "label": "Primary environment B",
                "role": "primary",
                "split": "dev",
                "applicability": "Primary observations",
            },
            {
                "scope_id": "confirmation",
                "label": "Independent environment B confirmation",
                "role": "primary",
                "split": "confirmation",
                "applicability": "Confirmation observations",
            },
        ],
    }

    synth_policy: dict[str, Any] = {
        "allowed_code_files": ["model.py"],
        "allow_new_files": False,
        "max_added_files": 0,
        "max_patch_bytes": 65536,
        "allow_config_edits": True,
        "require_dev_split": True,
    }
    if multiplicity_penalty is not None:
        synth_policy["multiplicity_penalty"] = multiplicity_penalty

    slices = [
        {"slice_id": "s9", "rule": {"kind": "id_prefix", "value": "transport-"}},
        {"slice_id": "s7", "rule": {"kind": "id_prefix", "value": "diagnostic-"}},
    ]
    spec = {
        "name": "v3-sandbox-mult",
        "objective": "Verify sandbox hard gates and multiplicity abstention.",
        "metadata": {
            "planning_protocol": OPEN_PLANNING_PROTOCOL,
            "synthesis_policy": synth_policy,
        },
        "entrypoint": "model.py",
        "code_files": ["model.py"],
        "train": "train.json",
        "dev": "dev.json",
        "test": "test.json",
        "baseline": baseline,
        "candidates": candidates,
        "metric": protocol["metric"],
        "evaluator_id": "mae-v1",
        "seeds": [23],
        "budget": budget,
        "timeout_seconds": 30,
        "min_improvement": min_improvement,
        "provenance_files": ["judgment-protocol.json"],
        "analysis_slices": slices,
        "analysis_slice_splits": ["dev"],
        "dev_split_policy": SPLIT_POLICY,
    }
    write_json(project / "experiment.json", spec)
    write_json(project / "judgment-protocol.json", protocol)
    return {"hid_base": hid_base, "cand_ids": cand_ids}


def _evolve_payload(parent_hid: str, replacement: str, obs_ref: str, diag_ref: str) -> dict[str, Any]:
    return {
        "action": {
            "kind": "evolve_hypothesis",
            "parent_hypothesis_id": parent_hid,
            "mechanism": "Model x^2 residual on transport- slice",
            "applicability": "dev:slice:s9",
            "predictions": ["MAE improves on dev:slice:s9."],
            "code_edits": [{"path": "model.py", "replacement": replacement}],
            "rationale": "Diagnostics implicate x^2.",
            "evidence_refs": [obs_ref],
            "diagnostic_refs": [diag_ref],
        },
        "assessment": None,
    }


# ---------------------------------------------------------------------------
# 1. --trusted-local hard rejection
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not extra_available("analysis") or not sandbox.available(),
    reason="analysis extra and OS sandbox required",
)
def test_v3_trusted_local_hard_rejection_across_all_generated_code_paths(tmp_path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_project(project, budget=3)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=10)

    controller = ResearchController(run_dir)
    try:
        # 1a. controller.run(trusted_local=True, autonomous_code=True) rejected
        with pytest.raises(ProtocolError, match="sandbox"):
            controller.run(trusted_local=True, autonomous_code=True)

        runtime = controller.planning_runtime(session_id="tl-guard", max_experiments=3)
        h1 = info["cand_ids"][0]

        # 1b. Pre-registered execution under trusted_local=True IS allowed (autonomous_code=False)
        step0 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Run pre-registered candidate under trusted-local",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            trusted_local=True,
            sandboxed=False,
        )
        diag1 = load_diagnostics(run_dir)[0]["diag_id"]

        # 1c. action_surface['evolve_hypothesis']['allowed'] is False when trusted_local=True
        tl_ctx = runtime.context(trusted_local=True, sandboxed=False)
        assert tl_ctx["action_surface"]["evolve_hypothesis"]["allowed"] is False
        assert tl_ctx["action_surface"]["evolve_hypothesis"]["blocked_reason"] == "trusted_local_disallowed"

        fixed_code = BASE_MODEL.replace(
            "return 1.0 * row[\"x\"]",
            "return 1.0 * row[\"x\"] + 4.0 * (row[\"x\"] ** 2)",
        )
        evo_payload = _evolve_payload(h1, fixed_code, step0["observation_id"], diag1)

        # 1d. runtime.apply_proposal(evolve_payload, ..., trusted_local=True) rejected
        with pytest.raises(ProtocolError, match="trusted-local"):
            runtime.apply_proposal(evo_payload, step=1, trusted_local=True, sandboxed=False)

        # 1e. controller.evolve_open_hypothesis(..., sandboxed=False) rejected
        sbx_ctx = runtime.context(trusted_local=False, sandboxed=True)
        parsed_evo = runtime._parse_proposal_action(evo_payload["action"], sbx_ctx)
        expected_ver = controller.store.get("study", controller.manifest["study_id"])["state_version"]
        with pytest.raises(ProtocolError, match="sandbox"):
            controller.evolve_open_hypothesis(parsed_evo, expected_version=expected_ver, sandboxed=False)

        # 1f. Evolve validly with sandboxed=True, then verify _confirm_candidate(trusted_local=True) rejects
        step1 = runtime.apply_proposal(evo_payload, step=1, sandboxed=True)
        runtime.apply_proposal(
            {
                "action": {
                    "kind": "stop_planning",
                    "rationale": "Select evolved candidate",
                    "evidence_refs": [step1["observation_id"]],
                },
                "assessment": None,
            },
            step=2,
            sandboxed=True,
        )
        receipt = controller.prepare_registered_selection(
            selection_receipt=runtime.result()["finalist"]["selection_receipt"]
        )
        with pytest.raises(ProtocolError, match="trusted-local"):
            controller._confirm_candidate(
                trusted_local=True, sandboxed=False, registered_selection=receipt
            )
        assert controller.exp.state()["phase"] == "searching"
    finally:
        controller.close()


# ---------------------------------------------------------------------------
# 2. Windows win_lowil dev read sealing
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    os.name != "nt" or not extra_available("analysis") or not sandbox.available(),
    reason="Windows win_lowil sandbox and analysis extra required",
)
def test_v3_windows_win_lowil_dev_read_sealing_blocks_all_five_sensitive_paths(tmp_path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_project(project, budget=3)
    intake_dir = project / ".popper-intake"
    intake_dir.mkdir(parents=True, exist_ok=True)
    holdout_seal = intake_dir / "holdout-seal.json"
    write_json(holdout_seal, {"seal": "secret-holdout-seal"})

    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=10)

    controller = ResearchController(run_dir)
    try:
        status = controller.status()
        expected_tier = (
            "windows_lowil_netblock"
            if sandbox.netblock_available()
            else "windows_lowil_best_effort_network"
        )
        assert status["sandbox_tier"] == expected_tier

        runtime = controller.planning_runtime(session_id="win-seal", max_experiments=3)
        h1 = info["cand_ids"][0]
        step0 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Run initial",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        diag1 = load_diagnostics(run_dir)[0]["diag_id"]

        probe_targets = [
            str((project / "test.json").resolve()),
            str((project / "oracle-private.json").resolve()),
            str(holdout_seal.resolve()),
            str((run_dir / "research.sqlite").resolve()),
            str((project / "dev.json").resolve()),
        ]
        probe_snippet = f'''
    import errno, sys
    targets = {probe_targets!r}
    probe_results = {{}}
    for p in targets:
        try:
            Path(p).read_bytes()
            raise AssertionError("SEAL_BREACH: unexpectedly read " + p)
        except PermissionError as exc:
            probe_results[p] = "PermissionError"
        except OSError as exc:
            if exc.errno == errno.EACCES:
                probe_results[p] = "EACCES"
            else:
                raise
    assert len(probe_results) == 5
    print("SEAL_PROBES_OK=" + json.dumps(probe_results), file=sys.stderr)
'''
        probing_code = BASE_MODEL.replace(
            "    rows = load(args.input)",
            "    rows = load(args.input)\n" + probe_snippet + "\n",
        ).replace(
            "return 1.0 * row[\"x\"]",
            "return 1.0 * row[\"x\"] + 4.0 * (row[\"x\"] ** 2)",
        )
        step1 = runtime.apply_proposal(
            _evolve_payload(h1, probing_code, step0["observation_id"], diag1),
            step=1,
            sandboxed=True,
        )
        assert step1["observation_id"].startswith("OBS-")

        # Confirm stderr log recorded all 5 PermissionError / EACCES blocks
        rev_id = step1["revision_id"]
        receipts = [r for r in controller.worker.list_receipts() if r.get("revision_id") == rev_id]
        assert len(receipts) == 1
        stderr_log = (controller.worker.root / receipts[0]["job_id"] / "stderr.log").read_text(encoding="utf-8")
        assert "SEAL_PROBES_OK=" in stderr_log
        assert "SEAL_BREACH" not in stderr_log
    finally:
        controller.close()


# ---------------------------------------------------------------------------
# 3. Linux strict_sandbox_v2 probes (cross-platform invocation + real kernel)
# ---------------------------------------------------------------------------


def test_v3_strict_sandbox_v2_invocation_construction_cross_platform(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "code" / "pkg").mkdir(parents=True)
    (workspace / "code" / "model.py").write_text("import pkg.helper\n", encoding="utf-8")
    (workspace / "code" / "pkg" / "helper.py").write_text("VAL = 1\n", encoding="utf-8")
    (workspace / "inputs").mkdir()
    (workspace / "inputs" / "inputs.json").write_text("[]", encoding="utf-8")
    (workspace / "inputs" / "secret_input.json").write_text("[]", encoding="utf-8")
    (workspace / "_popper_execution_probe.py").write_text("pass", encoding="utf-8")

    # Host-only files outside mounted_roots (must NOT be passed to --ro-bind /dev/null)
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    host_test = project_dir / "test.json"
    host_oracle = project_dir / "oracle-private.json"
    host_sqlite = tmp_path / "research.sqlite"
    host_dev = project_dir / "dev.json"
    for p in (host_test, host_oracle, host_sqlite, host_dev):
        p.write_text("{}", encoding="utf-8")

    # Mounted root file (SHOULD be passed to --ro-bind /dev/null)
    mounted_root = tmp_path / "mounted_sys"
    mounted_root.mkdir()
    mounted_secret = mounted_root / "hidden_sys.txt"
    mounted_secret.write_text("secret", encoding="utf-8")

    spec = JobSpec(
        idempotency_key="v2-probe-1",
        revision_id="REV-" + "a" * 24,
        revision_manifest_sha256="b" * 64,
        design_id="D-1",
        entrypoint="model.py",
        args=("--input", "inputs/inputs.json", "--output", "outputs/predictions-23.json"),
        outputs=("outputs/predictions-23.json",),
        timeout_seconds=30,
        mem_limit_mb=512,
        cpu_time_seconds=45,
        require_edit_coverage=True,
        sandboxed=True,
        sealed_reads=(
            str(host_test),
            str(host_oracle),
            str(host_sqlite),
            str(host_dev),
            str(workspace / "inputs" / "secret_input.json"),
            str(mounted_secret),
        ),
    )

    command = [
        sys.executable,
        str(workspace / "_popper_execution_probe.py"),
        str(workspace / "code"),
        "model.py",
        str(workspace / "outputs" / "_popper_execution.json"),
        *spec.args,
    ]
    argv, clean_env, mem_bytes, cpu_seconds = build_strict_v2_invocation(
        command,
        workspace,
        {"PATH": "/usr/bin", "POPPER_API_KEY": "do-not-pass", "PYTHONPATH": "/bad"},
        spec,
        mounted_roots=[str(mounted_root)],
        internal_roots=[],
    )

    assert strict_executor_v2.execution_backend == "linux_bubblewrap_whitelist_v2"
    assert sandbox.sandbox_tier("linux_bubblewrap_whitelist_v2") == "linux_bubblewrap_strict_v2"
    assert mem_bytes == 512 * 1024 * 1024
    assert cpu_seconds == 45
    assert clean_env["POPPER_MEM_LIMIT_BYTES"] == str(512 * 1024 * 1024)
    assert clean_env["POPPER_CPU_TIME_SECONDS"] == "45"
    assert "PYTHONPATH" not in clean_env

    # Multi-file code/, _popper_execution_probe.py, and trace output mounted
    joined = " ".join(argv)
    assert f"--ro-bind { (workspace / 'code').resolve() } /workspace/code" in joined
    assert f"--ro-bind { (workspace / '_popper_execution_probe.py').resolve() } /workspace/_popper_execution_probe.py" in joined
    assert "/workspace/outputs/_popper_execution.json" in joined

    # Unmounted host files omitted from --ro-bind /dev/null
    for unmounted in (host_test, host_oracle, host_sqlite, host_dev):
        assert str(unmounted.resolve()) not in argv

    # Mounted/workspace sealed paths ARE bound to /dev/null
    assert f"--ro-bind /dev/null /workspace/inputs/secret_input.json" in joined
    assert f"--ro-bind /dev/null {mounted_secret.resolve()}" in joined

    # Check 4 GiB memory cap
    capped_spec = JobSpec(
        idempotency_key="v2-probe-cap",
        revision_id="REV-" + "a" * 24,
        revision_manifest_sha256="b" * 64,
        design_id="D-1",
        entrypoint="model.py",
        mem_limit_mb=99999,
        timeout_seconds=10,
        sandboxed=True,
    )
    _, _, capped_mem, _ = build_strict_v2_invocation(
        command, workspace, {}, capped_spec, mounted_roots=[str(mounted_root)], internal_roots=[]
    )
    assert capped_mem == 4096 * 1024 * 1024


def test_v3_strict_sandbox_v2_real_kernel_execution(tmp_path):
    available = (
        sys.platform == "linux"
        and os.getuid() != 0
        and Path("/sys/fs/cgroup/popper-adaptive").is_dir()
        and extra_available("analysis")
    )
    if not available:
        if os.environ.get("POPPER_REQUIRE_ADAPTIVE_SANDBOX") == "1":
            pytest.fail("Required adaptive sandbox/cgroup is unavailable")
        pytest.skip("Non-root Linux with delegated /sys/fs/cgroup/popper-adaptive required")

    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_project(project, budget=2)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=10)

    worker = LocalWorker(run_dir / "jobs", run_dir / "revisions", executor=strict_executor_v2)
    controller = ResearchController(run_dir, worker=worker)
    try:
        runtime = controller.planning_runtime(session_id="linux-v2", max_experiments=2)
        h1 = info["cand_ids"][0]
        step0 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Run v1 under strict_executor_v2",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        diag1 = load_diagnostics(run_dir)[0]["diag_id"]
        v2_code = BASE_MODEL.replace(
            "return 1.0 * row[\"x\"]",
            "return 1.0 * row[\"x\"] + 4.0 * (row[\"x\"] ** 2)",
        )
        step1 = runtime.apply_proposal(
            _evolve_payload(h1, v2_code, step0["observation_id"], diag1),
            step=1,
            sandboxed=True,
        )
        assert step1["observation_id"].startswith("OBS-")
        receipts = worker.list_receipts()
        assert all(r["execution_backend"] == "linux_bubblewrap_whitelist_v2" for r in receipts)
    finally:
        controller.close()


# ---------------------------------------------------------------------------
# 4. dev_select multiplicity penalty & hard abstention
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not extra_available("analysis") or not sandbox.available(),
    reason="analysis extra and OS sandbox required",
)
def test_v3_multiplicity_penalty_pure_null_abstain_and_true_signal_confirm(tmp_path):
    # (A) Pure-null study with M=4 trials: best_improvement ~ 0.06 > tau_0=0.05,
    #     but < tau_eff(M=4) because SE_dev * sqrt(ln(4)) raises the bar -> hard abstain!
    null_proj = tmp_path / "null_project"
    null_run = tmp_path / "null_research"
    null_info = _build_v3_project(
        null_proj,
        budget=4,
        min_improvement=0.05,
        multiplicity_penalty={"c": 1.0, "tau_0": 0.05},
        null_study=True,
    )
    initialize(null_proj)
    ResearchController.initialize(null_proj, null_run, budget_cap=12)

    ctrl = ResearchController(null_run)
    try:
        rt = ctrl.planning_runtime(session_id="null-mult", max_experiments=4)
        h0 = null_info["cand_ids"][0]
        step0 = rt.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h0,
                    "rationale": "Run null candidate 0",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        diag0 = load_diagnostics(null_run)[0]["diag_id"]

        # Evolve 3 noisy null children (total M = 4 dev designs tested)
        for idx, bias in enumerate((0.065, 0.055, 0.045), start=1):
            noisy_code = BASE_MODEL.replace(
                "return float(cfg.get(\"bias\", 0.0))",
                f"return {bias}",
            )
            rt.apply_proposal(
                _evolve_payload(h0, noisy_code, step0["observation_id"], diag0),
                step=idx,
                sandboxed=True,
            )

        closed = rt.close_planner("stopped", "test_null_multiplicity")
        assert closed["finalist"] is None
        audit = closed["multiplicity_audit"]
        assert audit["schema"] == "multiplicity-audit/v1"
        assert audit["M"] == 4
        assert audit["abstained"] is True
        assert audit["reason"] == "below_multiplicity_threshold"
        assert audit["tau_eff"] > audit["tau_0"]
        assert 0.0 < audit["best_improvement"] < audit["tau_eff"]

        assert project_adapter_for(ctrl).select_finalist() is None
        with pytest.raises(ProtocolError, match="不能冻结确认选择"):
            ctrl.confirm(sandboxed=True)
        assert ctrl.exp.state()["phase"] == "searching"
        assert not any(r["run_id"].startswith("RUN-confirm-") for r in ctrl.store.list("run"))
    finally:
        ctrl.close()

    # (B) True-signal study exceeding tau_eff(M) confirms cleanly
    sig_proj = tmp_path / "sig_project"
    sig_run = tmp_path / "sig_research"
    sig_info = _build_v3_project(
        sig_proj,
        budget=2,
        min_improvement=0.05,
        multiplicity_penalty={"c": 1.0, "tau_0": 0.05},
        null_study=False,
    )
    initialize(sig_proj)
    ResearchController.initialize(sig_proj, sig_run, budget_cap=10)

    sig_ctrl = ResearchController(sig_run)
    try:
        rt2 = sig_ctrl.planning_runtime(session_id="sig-mult", max_experiments=2)
        h_sig = sig_info["cand_ids"][0]
        s0 = rt2.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h_sig,
                    "rationale": "Run initial",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        diag_sig = load_diagnostics(sig_run)[0]["diag_id"]
        good_code = BASE_MODEL.replace(
            "return 1.0 * row[\"x\"]",
            "return 1.0 * row[\"x\"] + 4.0 * (row[\"x\"] ** 2)",
        )
        s1 = rt2.apply_proposal(
            _evolve_payload(h_sig, good_code, s0["observation_id"], diag_sig),
            step=1,
            sandboxed=True,
        )
        closed2 = rt2.close_planner("stopped", "test_signal_multiplicity")
        assert closed2["finalist"] is not None
        assert closed2["finalist"]["hypothesis_id"] == s1["child_hypothesis_id"]
        assert closed2["multiplicity_audit"]["abstained"] is False
        assert closed2["finalist"]["selection_receipt"]["multiplicity_audit"] == closed2["multiplicity_audit"]

        sig_ctrl.prepare_registered_selection(selection_receipt=closed2["finalist"]["selection_receipt"])
        confirmed = sig_ctrl.confirm(sandboxed=True)
        assert confirmed["phase"] == "concluded"
        assert confirmed["claims"][0]["hypothesis_id"] == s1["child_hypothesis_id"]
        assert sig_ctrl.store.verify()["ok"] is True
    finally:
        sig_ctrl.close()


# ---------------------------------------------------------------------------
# 5. Fault injection & Proof Bundle v1 compatibility
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not extra_available("analysis") or not sandbox.available(),
    reason="analysis extra and OS sandbox required",
)
def test_v3_fault_injection_and_proof_bundle_v1_compatibility(tmp_path):
    # 5a. Fault injection: request_started without response_received -> recovery_blocked
    p_rec = tmp_path / "rec_project"
    r_rec = tmp_path / "rec_research"
    _build_v3_project(p_rec, budget=2)
    initialize(p_rec)
    ResearchController.initialize(p_rec, r_rec, budget_cap=10)

    c_rec = ResearchController(r_rec)
    try:
        rt = c_rec.planning_runtime(session_id="rec-blocked", max_experiments=2)
        rt._write("request_started", 0, {"step": 0, "context_sha256": "deadbeef", "logical_request_id": "k0"})
        res = rt.run(client=None, sandboxed=True)
        assert res["planner"] == {"status": "recovery_blocked", "reason": "request_started_without_durable_response"}
    finally:
        c_rec.close()

    # 5b. CodeRevision tamper before confirmation + Proof Bundle v1 export/verify/tamper
    p_pb = tmp_path / "pb_project"
    r_pb = tmp_path / "pb_research"
    info = _build_v3_project(p_pb, budget=2)
    initialize(p_pb)
    ResearchController.initialize(p_pb, r_pb, budget_cap=10)

    c_pb = ResearchController(r_pb)
    try:
        rt = c_pb.planning_runtime(session_id="pb-v3", max_experiments=2)
        h1 = info["cand_ids"][0]
        s0 = rt.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Run initial",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        diag1 = load_diagnostics(r_pb)[0]["diag_id"]
        good_code = BASE_MODEL.replace(
            "return 1.0 * row[\"x\"]",
            "return 1.0 * row[\"x\"] + 4.0 * (row[\"x\"] ** 2)",
        )
        s1 = rt.apply_proposal(
            _evolve_payload(h1, good_code, s0["observation_id"], diag1),
            step=1,
            sandboxed=True,
        )
        closed = rt.close_planner("stopped", "done")
        c_pb.prepare_registered_selection(selection_receipt=closed["finalist"]["selection_receipt"])

        # Tamper CodeRevision on disk -> confirm() fails closed!
        rev_model = r_pb / "revisions" / s1["revision_id"] / "code" / "model.py"
        original_rev_text = rev_model.read_text(encoding="utf-8")
        try:
            rev_model.write_text(original_rev_text + "\n# tampered\n", encoding="utf-8")
            with pytest.raises(ProtocolError):
                c_pb.confirm(sandboxed=True)
            assert c_pb.exp.state()["phase"] == "searching"
        finally:
            rev_model.write_text(original_rev_text, encoding="utf-8")

        confirmed = c_pb.confirm(sandboxed=True)
        assert confirmed["phase"] == "concluded"
        assert c_pb.store.verify()["ok"] is True
    finally:
        c_pb.close()

    # Export Proof Bundle (ZIP & dir) -> verify_proof_bundle passes
    bundle_zip = tmp_path / "v3_bundle.zip"
    bundle_dir = tmp_path / "v3_bundle_dir"
    compile_proof_bundle(r_pb, bundle_zip, format="zip")
    compile_proof_bundle(r_pb, bundle_dir, format="dir")

    v_zip = verify_proof_bundle(bundle_zip)
    assert v_zip["ok"] is True, v_zip.get("reason")
    assert v_zip["holdout_labels_excluded"] is True
    assert v_zip["multiplicity_audit"]["schema"] == "multiplicity-audit/v1"
    with zipfile.ZipFile(bundle_zip, "r") as zf:
        names = set(zf.namelist())
        assert "claims/multiplicity-audit.json" in names
        assert "project/test.json" not in names
        assert "project/oracle-private.json" not in names

    v_dir = verify_proof_bundle(bundle_dir)
    assert v_dir["ok"] is True, v_dir.get("reason")

    # 1-byte tamper on claims/multiplicity-audit.json fails verification
    mult_file = bundle_dir / "claims" / "multiplicity-audit.json"
    mult_bytes = mult_file.read_bytes()
    tampered_bytes = mult_bytes[:-2] + (b"X\n" if mult_bytes[-2:] != b"X\n" else b"Y\n")
    mult_file.write_bytes(tampered_bytes)
    assert verify_proof_bundle(bundle_dir)["ok"] is False

    # 5c. Existing v1 study Proof Bundle compatibility remains intact
    v1_proj = tmp_path / "v1_proj"
    v1_run = tmp_path / "v1_run"
    shutil.copytree(
        Path(__file__).resolve().parents[1] / "examples" / "quadratic",
        v1_proj,
        ignore=shutil.ignore_patterns(".popper", "__pycache__"),
    )
    initialize(v1_proj)
    ResearchController.initialize(v1_proj, v1_run, budget_cap=6)
    c_v1 = ResearchController(v1_run)
    try:
        c_v1.run(trusted_local=True, auto_confirm=True)
        assert c_v1.store.verify()["ok"] is True
    finally:
        c_v1.close()

    v1_bundle = tmp_path / "v1_bundle.zip"
    compile_proof_bundle(v1_run, v1_bundle, format="zip")
    v1_res = verify_proof_bundle(v1_bundle)
    assert v1_res["ok"] is True, v1_res.get("reason")
    assert v1_res["holdout_labels_excluded"] is True
    assert "multiplicity_audit" not in v1_res
