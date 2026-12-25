"""Tests for M7-M2 Tier-2/Tier-3 long-horizon evaluation, dual ablation, and FDR gate."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from popper import sandbox
from popper.capabilities import extra_available
from popper.core import ProtocolError, initialize, read_json, write_json
from popper.research.controller import ResearchController
from popper.research.diagnostics import load_diagnostics
from popper.research.long_horizon_benchmark import (
    ARMS,
    REPORT_SCHEMA,
    build_cell_schedule,
    build_task_project,
    check_live_preconditions,
    evaluate_gates,
    parse_model_specs,
    run_long_horizon_benchmark,
    run_single_cell,
)
from popper.research.runtime import ResearchRuntime
from evaluation.run_transfer_pilot_v3 import run_cli as run_transfer_v3_cli
from scripts.run_long_horizon_eval import main as run_long_horizon_cli


# ---------------------------------------------------------------------------
# 1. Multi-model parsing & --live precondition checks (pure fast unit tests)
# ---------------------------------------------------------------------------


def test_parse_model_specs_and_live_preconditions(tmp_path, monkeypatch):
    specs = parse_model_specs(
        "qwen3.8-flash@https://maas.example.com/v1,deepseek-v3@http://localhost:8000/v1"
    )
    assert len(specs) == 2
    assert specs[0]["model"] == "qwen3.8-flash"
    assert specs[0]["base_url"] == "https://maas.example.com/v1"
    assert specs[1]["model"] == "deepseek-v3"
    assert specs[1]["base_url"] == "http://localhost:8000/v1"

    ep_file = tmp_path / "endpoints.json"
    write_json(ep_file, {"m_custom": {"base_url": "https://api.example.com/v1", "api_key_env": "CUSTOM_KEY"}})
    specs_ep = parse_model_specs("m_custom", model_endpoints=str(ep_file))
    assert specs_ep[0]["api_key_env"] == "CUSTOM_KEY"

    # Missing API key fails closed
    monkeypatch.delenv("POPPER_API_KEY", raising=False)
    monkeypatch.delenv("CUSTOM_KEY", raising=False)
    with pytest.raises(ProtocolError, match="API key|Windows"):
        check_live_preconditions(
            specs_ep,
            require_strict_sandbox=False,
            allow_windows_lowil=True,
        )

    # Remote non-HTTPS endpoint fails closed
    monkeypatch.setenv("CUSTOM_KEY", "test-key")
    bad_specs = parse_model_specs("bad@http://remote.example.com/v1")
    with pytest.raises(ProtocolError, match="HTTPS"):
        check_live_preconditions(
            bad_specs,
            require_strict_sandbox=False,
            allow_windows_lowil=True,
        )

    # Windows host without --allow-windows-lowil fails closed
    if os.name == "nt":
        with pytest.raises(ProtocolError, match="allow-windows-lowil"):
            check_live_preconditions(
                specs_ep,
                require_strict_sandbox=False,
                allow_windows_lowil=False,
            )

    # --require-strict-sandbox fails closed when not linux_bubblewrap_strict_v2
    if sandbox.sandbox_tier() != "linux_bubblewrap_strict_v2":
        with pytest.raises(ProtocolError, match="require-strict-sandbox"):
            check_live_preconditions(
                specs_ep,
                require_strict_sandbox=True,
                allow_windows_lowil=True,
            )


def test_t01_offline_synthetic_fallback_and_procedural_tier3_non_memorizable(tmp_path):
    empty_cache = tmp_path / "empty_cache"
    empty_cache.mkdir()
    proj_t01 = tmp_path / "t01_proj"
    info_t01 = build_task_project("T01_v3", proj_t01, seed=0, cache_dir=empty_cache, offline=True)
    assert info_t01["t01_source"] == "offline_synthetic_fallback"
    assert info_t01["public_data_pretraining_exposure_unknown"] is False
    model_src = (proj_t01 / "model.py").read_text(encoding="utf-8")
    assert "clean_config" in model_src
    assert 'startswith("_")' in model_src

    proj_lh1_a = tmp_path / "lh1_a"
    proj_lh1_b = tmp_path / "lh1_b"
    info_a = build_task_project("LH01_shifted_quadratic", proj_lh1_a, seed=1)
    info_b = build_task_project("LH01_shifted_quadratic", proj_lh1_b, seed=7)
    assert info_a["public_data_pretraining_exposure_unknown"] is False
    assert info_b["public_data_pretraining_exposure_unknown"] is False
    assert info_a["oracle"]["a"] != info_b["oracle"]["a"] or info_a["oracle"]["b"] != info_b["oracle"]["b"]


def test_schedule_and_gate_evaluation_contracts():
    sched_smoke = build_cell_schedule(mode="offline_smoke", arms=ARMS)
    for arm in ARMS:
        arm_nulls = [c for c in sched_smoke if c["arm"] == arm and c["task_id"] in {"T03_v3", "LH03_pure_noise_null"}]
        assert len(arm_nulls) == 5

    sched_full = build_cell_schedule(mode="offline", arms=ARMS)
    for arm in ARMS:
        arm_nulls = [c for c in sched_full if c["arm"] == arm and c["task_id"] in {"T03_v3", "LH03_pure_noise_null"}]
        assert len(arm_nulls) >= 20

    sched_t2 = build_cell_schedule(mode="offline", arms=ARMS, tier2_only=True)
    assert len(sched_t2) == 27

    failing = {
        "fixed_queue": {
            "cells_total": 9, "positive_shifted_total": 3, "revision_rate": 0.0,
            "post_refutation_recovery": 0.0, "confirmation_pass_rate": 0.0,
            "action_contract_rejected_rate": 0.0, "unknown_usage_tokens": 0,
            "proof_bundle_v2_verify_rate": 1.0, "null_cells_total": 20,
            "null_abstained_count": 20, "null_false_discoveries": 0, "false_discovery_rate": 0.0,
        },
        "no_diagnostics": {
            "cells_total": 9, "positive_shifted_total": 3, "revision_rate": 1.0,
            "post_refutation_recovery": 0.0, "confirmation_pass_rate": 0.0,
            "action_contract_rejected_rate": 0.0, "unknown_usage_tokens": 0,
            "proof_bundle_v2_verify_rate": 1.0, "null_cells_total": 20,
            "null_abstained_count": 20, "null_false_discoveries": 0, "false_discovery_rate": 0.0,
        },
        "full_v3": {
            "cells_total": 9, "positive_shifted_total": 3, "revision_rate": 1.0,
            "post_refutation_recovery": 1.0, "confirmation_pass_rate": 1.0,
            "action_contract_rejected_rate": 0.0, "unknown_usage_tokens": 0,
            "proof_bundle_v2_verify_rate": 1.0, "null_cells_total": 20,
            "null_abstained_count": 18, "null_false_discoveries": 2, "false_discovery_rate": 0.10,
        },
    }
    assert evaluate_gates(failing, mode="offline")["passed"] is False


# ---------------------------------------------------------------------------
# 2. Scoped opt-in allow_diagnostic_free_evolution ablation wiring tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not extra_available("analysis") or not sandbox.available(),
    reason="analysis extra and OS sandbox required",
)
def test_allow_diagnostic_free_evolution_opt_in_and_default_strictness(tmp_path):
    proj = tmp_path / "proj"
    run_dir = tmp_path / "research"
    info = build_task_project("LH01_shifted_quadratic", proj, seed=0)
    initialize(proj)
    ResearchController.initialize(proj, run_dir, budget_cap=10)

    ctrl = ResearchController(run_dir)
    try:
        # Default runtime strictly enforces DIAG-* (diagnostic_ref_required)
        rt_default = ctrl.planning_runtime(session_id="default-strict", max_experiments=3)
        h1 = info["cand_ids"][0]
        step0 = rt_default.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Run baseline candidate",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        assert load_diagnostics(run_dir)

        evolved_code = (proj / "model.py").read_text(encoding="utf-8").replace(
            "return [1.0, x]",
            "return [1.0, x, x * x]",
        )
        bad_payload = {
            "action": {
                "kind": "evolve_hypothesis",
                "parent_hypothesis_id": h1,
                "mechanism": "Add quadratic x^2 term",
                "applicability": "dev:slice:s9",
                "predictions": ["MAE drops"],
                "code_edits": [{"path": "model.py", "replacement": evolved_code}],
                "rationale": "Try quadratic without diag ref",
                "evidence_refs": [step0["observation_id"]],
                "diagnostic_refs": [],
            },
            "assessment": None,
        }
        ctx_default = rt_default.context(sandboxed=True)
        assert len(ctx_default["diagnostics"]["entries"]) >= 1
        parsed = rt_default._parse_proposal_action(bad_payload["action"], ctx_default)
        with pytest.raises(ProtocolError) as err_rt:
            rt_default._validate_action(parsed, ctx_default)
        assert err_rt.value.details == [{"path": "action.diagnostic_refs", "rule": "diagnostic_ref_required"}]

        with pytest.raises(ProtocolError) as err_ctrl:
            ctrl.evolve_open_hypothesis(
                parsed,
                expected_version=ctrl.store.get("study", ctrl.manifest["study_id"])["state_version"],
                sandboxed=True,
            )
        assert err_ctrl.value.details == [{"path": "action.diagnostic_refs", "rule": "diagnostic_ref_required"}]

        # Opt-in allow_diagnostic_free_evolution=True suppresses diagnostics/lineage/priors
        # and waives diagnostic_ref_required, while still rejecting unknown DIAG-* and empty diffs
        rt_nd = ctrl.planning_runtime(
            session_id="no-diag-ablation",
            max_experiments=3,
            allow_diagnostic_free_evolution=True,
        )
        ctx_nd = rt_nd.context(sandboxed=True)
        assert ctx_nd["diagnostics"]["entries"] == []
        assert ctx_nd["diagnostics"].get("suppressed_by_ablation") is True
        assert ctx_nd["action_surface"]["evolve_hypothesis"]["available_diagnostic_refs"] == []
        assert ctx_nd["evolution_lineage"]["refuted_patterns"] == []
        assert ctx_nd["retrieval_priors"]["priors"] == []

        # Forged unknown DIAG-* is still rejected
        forged_payload = {
            **bad_payload,
            "action": {**bad_payload["action"], "diagnostic_refs": ["DIAG-deadbeefdeadbeef"]},
        }
        forged_parsed = rt_nd._parse_proposal_action(forged_payload["action"], ctx_nd)
        with pytest.raises(ProtocolError) as err_forged:
            rt_nd._validate_action(forged_parsed, ctx_nd)
        assert err_forged.value.details == [{"path": "action.diagnostic_refs", "rule": "unknown_diagnostic"}]

        # Empty diagnostic_refs succeeds under opt-in ablation
        step1 = rt_nd.apply_proposal(bad_payload, step=1, sandboxed=True)
        assert step1["child_hypothesis_id"].startswith("H-evo-")
        assert step1["observation_id"].startswith("OBS-")
    finally:
        ctrl.close()


# ---------------------------------------------------------------------------
# 3. End-to-end Dual Ablation, Null FDR Gate & Proof Bundle v2 tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not extra_available("analysis") or not sandbox.available(),
    reason="analysis extra and OS sandbox required",
)
def test_end_to_end_dual_ablation_and_null_fdr_and_cli_entrypoints(tmp_path):
    out = tmp_path / "bench"
    # Run compact end-to-end benchmark across all 3 arms, shifted tasks + null controls
    report = run_long_horizon_benchmark(
        out,
        mode="offline_smoke",
        arms=ARMS,
        null_repeats=1,
        cache_dir=tmp_path / "no_cache",
    )
    assert report["schema"] == REPORT_SCHEMA
    assert report["offline_zero_network"] is True
    assert report["gate_passed"] is True, report["gate_checks"]
    assert report["historical_baseline"] is None
    assert report["proof_bundle_v2_audit"]["verify_rate"] == 1.0

    full = report["ablation_comparison"]["full_v3"]
    nd = report["ablation_comparison"]["no_diagnostics"]
    fq = report["ablation_comparison"]["fixed_queue"]

    assert full["revision_rate"] >= 0.67
    assert full["post_refutation_recovery"] >= 0.50
    assert full["post_refutation_recovery"] > nd["post_refutation_recovery"]
    assert full["post_refutation_recovery"] > fq["post_refutation_recovery"]
    assert full["confirmation_pass_rate"] > fq["confirmation_pass_rate"]
    assert full["confirmation_pass_rate"] >= nd["confirmation_pass_rate"]
    assert full["unknown_usage_tokens"] == 0
    assert full["action_contract_rejected_rate"] <= 0.02

    for arm in ARMS:
        arm_null = report["null_fdr_gate"]["per_arm"][arm]
        assert arm_null["null_false_discoveries"] == 0
        assert arm_null["false_discovery_rate"] <= 0.05

    assert (out / "long_horizon_report.json").is_file()
    summary_md = (out / "long_horizon_summary.md").read_text(encoding="utf-8")
    assert "Offline deterministic planners" in summary_md
    assert "windows_lowil" in summary_md or "linux_bubblewrap" in summary_md

    # Verify transfer_pilot_v3 --status CLI and optional --baseline-report wiring
    v3_out = tmp_path / "v3_out"
    baseline_stub = tmp_path / "baseline_stub.json"
    write_json(baseline_stub, {"schema": "transfer-report/v2", "status": "completed", "planned": 27, "cells": [], "confirmations": []})
    rc_status_before = run_transfer_v3_cli(["--status", "--out", str(v3_out)])
    assert rc_status_before == 0

    rc_v3 = run_transfer_v3_cli([
        "--offline-smoke",
        "--ablations", "fixed_queue,full_v3",
        "--baseline-report", str(baseline_stub),
        "--cache-dir", str(tmp_path / "no_cache"),
        "--out", str(v3_out),
    ])
    assert rc_v3 == 0
    v3_rep = read_json(v3_out / "long_horizon_report.json")
    assert v3_rep["cohort_schema"] == "transfer-pilot/v3"
    assert v3_rep["historical_baseline"]["schema"] == "transfer-report/v2"
    assert (v3_out / "protocol.json").is_file()
    assert run_transfer_v3_cli(["--status", "--out", str(v3_out)]) == 0
