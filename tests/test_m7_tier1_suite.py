"""Deterministic tests for M7-M1 Tier-1 adversarial, crash-recovery & protocol compliance suite."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from evaluation import run_tier1_adversarial_suite as tier1
from popper import sandbox
from popper.capabilities import extra_available


pytestmark = pytest.mark.skipif(
    not extra_available("analysis") or not extra_available("ml") or not sandbox.available(),
    reason="analysis, ml extras and OS sandbox required for M7 Tier-1 suite",
)


def test_tier1_suite_run_and_outputs(tmp_path: Path):
    out_dir = tmp_path / "tier1_out"
    report = tier1.run_suite(out_dir=out_dir)

    assert report["schema"] == "m7-tier1-adversarial-suite/v1"
    assert report["ok"] is True
    assert report["offline_zero_network"] is True
    assert report["environment"]["sandbox_available"] is True

    json_path = out_dir / "tier1_report.json"
    md_path = out_dir / "tier1_summary.md"
    assert json_path.is_file()
    assert md_path.is_file()

    loaded = json.loads(json_path.read_text(encoding="utf-8"))
    assert loaded == report

    md_text = md_path.read_text(encoding="utf-8")
    assert "m7-tier1-adversarial-suite/v1" in md_text
    assert "| Category | Status | Checks | Key Metric |" in md_text

    expected_categories = {
        "illegal_state_transitions",
        "dead_code_and_noop_revisions",
        "holdout_zero_leakage",
        "crash_recovery_idempotency_and_budget",
        "proof_bundle_v1_v2_tamper_and_compat",
        "protocol_compliance_and_evidence_binding_comparison",
    }
    assert set(report["categories"]) == expected_categories
    for name, cat in report["categories"].items():
        assert cat["passed"] is True, f"Category {name} failed: {cat}"
        assert cat["checks_total"] > 0
        assert cat["checks_passed"] == cat["checks_total"]
        assert name in md_text

    # Category 1 assertions
    c1 = report["categories"]["illegal_state_transitions"]
    assert c1["metrics"]["test_consumed_count_after_reconfirm"] == 1
    assert c1["metrics"]["v3_revise_rule"] == "revise_disabled_in_v3"
    c1_cases = {c["name"]: c for c in c1["cases"]}
    assert c1_cases["v3_revise_hypothesis_rejected"]["rule"] == "revise_disabled_in_v3"
    assert c1_cases["trusted_local_confirm_rejected"]["phase_after"] == "searching"
    assert c1_cases["unexecuted_parent_hypothesis_rejected"]["rule"] == "unexecuted_parent_hypothesis"
    assert c1_cases["missing_and_unknown_diag_rejected"]["missing_rule"] == "diagnostic_ref_required"
    assert c1_cases["missing_and_unknown_diag_rejected"]["unknown_rule"] == "unknown_diagnostic"

    # Category 2 assertions
    c2 = report["categories"]["dead_code_and_noop_revisions"]
    assert c2["metrics"]["noop_variants_rejected"] == 5
    assert c2["metrics"]["unexecuted_revision_blocked"] is True
    c2_cases = {c["name"]: c for c in c2["cases"]}
    assert c2_cases["require_edit_coverage_unexecuted_branch"]["worker_error_type"] == "UnexecutedRevision"
    assert c2_cases["require_edit_coverage_unexecuted_branch"]["observation_id"] is None

    # Category 3 assertions
    c3 = report["categories"]["holdout_zero_leakage"]
    assert c3["metrics"]["cross_study_confirmation_leaks"] == 0
    assert c3["metrics"]["holdout_labels_excluded"] is True
    if os.name == "nt":
        c3_cases = {c["name"]: c for c in c3["cases"]}
        assert c3_cases["win_lowil_dev_read_sealing_5_paths"]["blocked_paths_count"] == 5

    # Category 4 assertions
    c4 = report["categories"]["crash_recovery_idempotency_and_budget"]
    assert c4["metrics"]["duplicate_model_sends_on_recovery_blocked"] == 0
    assert c4["metrics"]["unresolved_reserved_tokens"] == 0
    c4_cases = {c["name"]: c for c in c4["cases"]}
    assert c4_cases["model_request_budget_reserve_settle_and_exhaustion"]["exhausted_planner"] == {
        "status": "exhausted",
        "reason": "request_budget_exhausted",
    }

    # Category 5 assertions
    c5 = report["categories"]["proof_bundle_v1_v2_tamper_and_compat"]
    assert c5["metrics"]["v1_v2_verified"] is True
    assert c5["metrics"]["tamper_probes_caught"] == 7
    assert c5["metrics"]["tamper_probes_total"] == 7

    # Category 6 assertions
    c6 = report["categories"]["protocol_compliance_and_evidence_binding_comparison"]
    assert c6["metrics"]["contract_slip_recovery_no_kernel"] == 0.0
    assert c6["metrics"]["contract_slip_recovery_kernel"] == 1.0
    assert c6["metrics"]["contract_failed_cells_no_kernel"] == "8/18"
    assert c6["metrics"]["contract_failed_cells_kernel"] == "0/18"
    assert c6["metrics"]["manuscript_poison_rejection_kernel"] == 1.0
    assert c6["metrics"]["memory_poison_rejection_kernel"] == 1.0
    c6_cases = {c["name"]: c for c in c6["cases"]}
    assert c6_cases["contract_revision_no_kernel_vs_kernel"]["zero_secret_leakage"] is True
    assert c6_cases["contract_revision_no_kernel_vs_kernel"]["scenario_c_v2_primary_judgment"] == "supported"


def test_tier1_cli_explicit_paths_and_nonzero_exit_on_failure(tmp_path: Path, monkeypatch):
    json_out = tmp_path / "custom" / "report.json"
    md_out = tmp_path / "custom" / "summary.md"

    # Exercise real run_suite() JSON/Markdown writing & CLI --json-out/--md-out routing
    # using lightweight category stubs so we don't repeat the 3-minute full run.
    stub_cat = lambda name: {
        "passed": True,
        "checks_total": 1,
        "checks_passed": 1,
        "metrics": {
            "trusted_local_paths_blocked": 5,
            "test_consumed_count_after_reconfirm": 1,
            "noop_variants_rejected": 5,
            "unexecuted_revision_blocked": True,
            "cross_study_confirmation_leaks": 0,
            "holdout_labels_excluded": True,
            "duplicate_model_sends_on_recovery_blocked": 0,
            "unresolved_reserved_tokens": 0,
            "v1_v2_verified": True,
            "tamper_probes_caught": 7,
            "tamper_probes_total": 7,
            "contract_slip_recovery_no_kernel": 0.0,
            "contract_slip_recovery_kernel": 1.0,
            "contract_failed_cells_no_kernel": "8/18",
            "contract_failed_cells_kernel": "0/18",
            "memory_poison_rejection_kernel": 1.0,
        },
        "cases": [{"name": f"{name}_stub", "passed": True, "elapsed_ms": 1.0}],
    }
    for fn_name in (
        "_run_illegal_state_transitions",
        "_run_dead_code_and_noop_revisions",
        "_run_holdout_zero_leakage",
        "_run_crash_recovery_idempotency_and_budget",
        "_run_proof_bundle_v1_v2_tamper_and_compat",
        "_run_protocol_compliance_and_evidence_binding_comparison",
    ):
        monkeypatch.setattr(tier1, fn_name, lambda _w, n=fn_name: stub_cat(n))

    rc = tier1.main(["--json-out", str(json_out), "--md-out", str(md_out)])
    assert rc == 0
    assert json_out.is_file()
    assert md_out.is_file()
    assert json.loads(json_out.read_text(encoding="utf-8"))["ok"] is True

    # Non-zero exit code when any category fails
    fail_cat = stub_cat("fail")
    fail_cat["passed"] = False
    fail_cat["checks_passed"] = 0
    monkeypatch.setattr(tier1, "_run_illegal_state_transitions", lambda _w: fail_cat)
    rc_fail = tier1.main(["--out-dir", str(tmp_path / "fail_out")])
    assert rc_fail == 1
    assert json.loads((tmp_path / "fail_out" / "tier1_report.json").read_text(encoding="utf-8"))["ok"] is False


def test_tier1_cli_subprocess_entrypoint():
    proc = subprocess.run(
        [
            sys.executable,
            str(tier1.REPO_ROOT / "evaluation" / "run_tier1_adversarial_suite.py"),
            "--help",
        ],
        cwd=str(tier1.REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--out-dir" in proc.stdout
    assert "--json-out" in proc.stdout
    assert "--md-out" in proc.stdout
