"""Black-box CLI acceptance tests for M7 (Leap 4).

Exercises the M7 CLI entrypoints strictly via subprocess/CLI under an offline
zero-network environment (dead proxy blackhole + stripped API keys) with real
kernel execution, real OS sandbox sealing, and non-mocked Proof Bundle v2
verification. Does not modify workspace files outside pytest tmp_path.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from evaluation import run_tier1_adversarial_suite as tier1
from popper import sandbox
from popper.capabilities import extra_available
from popper.research.proof_bundle import VERIFICATION_LEVEL_V2, verify_proof_bundle

REPO_ROOT = Path(__file__).resolve().parent.parent
CAL_CORPUS = REPO_ROOT / "tests" / "fixtures" / "scoop-real-calibration"
CTRL_CORPUS = REPO_ROOT / "tests" / "fixtures" / "scoop-controlled"


def _offline_env() -> dict[str, str]:
    """Return subprocess env that blocks external HTTP/HTTPS via blackhole proxy."""
    env = os.environ.copy()
    for key in ("POPPER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "POPPER_CHAT_BASE_URL"):
        env.pop(key, None)
    env["HTTP_PROXY"] = "http://127.0.0.1:9"
    env["HTTPS_PROXY"] = "http://127.0.0.1:9"
    env["ALL_PROXY"] = "http://127.0.0.1:9"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["PYDANTIC_AI_NO_BANNER"] = "1"
    return env


def _run_cli(args: list[str], *, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *args],
        cwd=str(REPO_ROOT),
        env=_offline_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _assert_real_proof_bundle_v2(bundle_zip: Path) -> dict[str, Any]:
    assert bundle_zip.is_file(), f"Missing Proof Bundle v2 archive: {bundle_zip}"
    res = verify_proof_bundle(bundle_zip)
    assert res["ok"] is True, res
    assert res["verification_level"] == VERIFICATION_LEVEL_V2
    assert res.get("bundle_version") == "v2"
    assert res["holdout_labels_excluded"] is True
    return res


# ---------------------------------------------------------------------------
# 1. CLI --help surface across all M7 entrypoints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cli_args", "expected_flags"),
    [
        (["evaluation/run_tier1_adversarial_suite.py", "--help"], ["--out-dir", "--json-out", "--md-out"]),
        (["scripts/run_long_horizon_eval.py", "--help"], ["--offline-smoke", "--offline", "--live", "--baseline-report", "--ablations"]),
        (["evaluation/run_transfer_pilot_v3.py", "--help"], ["--offline-smoke", "--offline", "--live", "--status", "--baseline-report"]),
        (["-m", "popper", "experiment", "evaluate", "scoop-fpr", "--help"], ["--out-dir"]),
    ],
)
def test_m7_cli_help_entrypoints(cli_args: list[str], expected_flags: list[str]):
    proc = _run_cli(cli_args, timeout=30)
    assert proc.returncode == 0, proc.stderr
    for flag in expected_flags:
        assert flag in proc.stdout


# ---------------------------------------------------------------------------
# 2. Tier-1 schema & Markdown rendering contract
# ---------------------------------------------------------------------------


def test_m7_tier1_schema_and_markdown_contract():
    assert tier1.SCHEMA == "m7-tier1-adversarial-suite/v1"
    sample_report = {
        "schema": tier1.SCHEMA,
        "ok": True,
        "offline_zero_network": True,
        "environment": {
            "platform": sys.platform,
            "sandbox_tier": sandbox.sandbox_tier(),
            "sandbox_available": sandbox.available(),
        },
        "elapsed_seconds": 0.12,
        "summary_table": [
            {
                "category": "illegal_state_transitions",
                "status": "PASS",
                "checks": "8/8",
                "key_metric": "trusted_local_paths_blocked=5",
            }
        ],
        "categories": {
            "illegal_state_transitions": {
                "passed": True,
                "checks_total": 8,
                "checks_passed": 8,
                "metrics": {"trusted_local_paths_blocked": 5},
                "cases": [{"name": "v3_revise_hypothesis_rejected", "passed": True, "elapsed_ms": 1.2}],
            }
        },
    }
    md = tier1.render_summary_markdown(sample_report)
    assert f"`{tier1.SCHEMA}`" in md
    assert "| Category | Status | Checks | Key Metric |" in md
    assert "`illegal_state_transitions`" in md
    assert "Offline Zero External Network" in md


# ---------------------------------------------------------------------------
# 3. R3: Scoop FPR calibration vs legacy controlled CLI comparison
# ---------------------------------------------------------------------------


def test_m7_scoop_fpr_calibration_vs_controlled_cli(tmp_path: Path):
    cal_out = tmp_path / "scoop_cal"
    cal_proc = _run_cli(
        ["-m", "popper", "experiment", "evaluate", "scoop-fpr", str(CAL_CORPUS), "--out-dir", str(cal_out)],
        timeout=60,
    )
    assert cal_proc.returncode == 0, cal_proc.stderr
    cal_stdout = json.loads(cal_proc.stdout)
    cal_json = json.loads((cal_out / "scoop_fpr_report.json").read_text(encoding="utf-8"))
    assert cal_stdout == cal_json
    assert cal_json["schema"] == "scoop-fpr-1.0"
    assert cal_json["corpus_schema"] == "scoop-real-calibration-1.0"
    assert cal_json["controlled_scoop_overlap_fpr"] is None
    assert isinstance(cal_json["real_novelty_fpr"], float)
    assert cal_json["real_novelty_fpr"] <= 0.10
    assert cal_json["positive_recall"] >= 0.75
    assert cal_json["adversarial_scoop_overlap_fpr"] >= 0.90
    assert cal_json["gate"]["passed"] is True
    assert cal_json["pass"] is True

    cal_md = cal_out / "scoop_fpr_report.md"
    assert cal_md.is_file()
    md_text = cal_md.read_text(encoding="utf-8")
    assert "## Gate Summary" in md_text
    assert "`real_novelty_fpr`" in md_text
    assert "`positive_recall`" in md_text
    assert "`adversarial_scoop_overlap_fpr`" in md_text
    assert "Offline Evaluator Boundary" in md_text

    ctrl_out = tmp_path / "scoop_ctrl"
    ctrl_proc = _run_cli(
        ["-m", "popper", "experiment", "evaluate", "scoop-fpr", str(CTRL_CORPUS), "--out-dir", str(ctrl_out)],
        timeout=60,
    )
    assert ctrl_proc.returncode == 0, ctrl_proc.stderr
    ctrl_json = json.loads((ctrl_out / "scoop_fpr_report.json").read_text(encoding="utf-8"))
    assert ctrl_json["schema"] == "scoop-fpr-1.0"
    assert ctrl_json["real_novelty_fpr"] is None
    assert ctrl_json["controlled_scoop_overlap_fpr"] == 0.0
    assert ctrl_json["adversarial_scoop_overlap_fpr"] == 1.0
    assert ctrl_json["pass"] is True
    assert not (ctrl_out / "scoop_fpr_report.md").exists()


# ---------------------------------------------------------------------------
# 4. R2: transfer-pilot/v3 (--status, --baseline-report, --offline-smoke, Bundle v2)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not extra_available("analysis") or not sandbox.available(),
    reason="analysis extra and OS sandbox required",
)
def test_m7_transfer_pilot_v3_status_baseline_and_offline_smoke(tmp_path: Path):
    v3_out = tmp_path / "v3_out"
    status_before = _run_cli(["evaluation/run_transfer_pilot_v3.py", "--status", "--out", str(v3_out)], timeout=30)
    assert status_before.returncode == 0, status_before.stderr
    assert json.loads(status_before.stdout)["status"] == "not_started"

    baseline_path = tmp_path / "v2_baseline.json"
    baseline_path.write_text(
        json.dumps({"schema": "transfer-report/v2", "status": "completed", "planned": 27, "cells": [], "confirmations": []}),
        encoding="utf-8",
    )

    run_proc = _run_cli(
        [
            "evaluation/run_transfer_pilot_v3.py",
            "--offline-smoke",
            "--ablations", "fixed_queue,full_v3",
            "--baseline-report", str(baseline_path),
            "--cache-dir", str(tmp_path / "no_cache"),
            "--out", str(v3_out),
        ],
        timeout=300,
    )
    assert run_proc.returncode == 0, run_proc.stderr
    stdout_summary = json.loads(run_proc.stdout)
    assert stdout_summary["schema"] == "m7-long-horizon-eval/v1"
    assert stdout_summary["cohort_schema"] == "transfer-pilot/v3"
    assert stdout_summary["mode"] == "offline_smoke"
    assert stdout_summary["gate_passed"] is True

    protocol = json.loads((v3_out / "protocol.json").read_text(encoding="utf-8"))
    assert protocol["schema"] == "transfer-pilot/v3"
    assert protocol["planning_protocol"] == "research-runtime/v3"
    assert protocol["comparison_schema"] == "open-unit-ci/v1"
    assert len(protocol["protocol_sha256"]) == 64

    report = json.loads((v3_out / "long_horizon_report.json").read_text(encoding="utf-8"))
    assert report == json.loads((v3_out / "report.json").read_text(encoding="utf-8"))
    assert report["offline_zero_network"] is True
    assert report["historical_baseline"]["schema"] == "transfer-report/v2"
    assert report["proof_bundle_v2_audit"]["verify_rate"] == 1.0

    # Non-mocked Proof Bundle v2 verification on evolved T02_v3 cell
    _assert_real_proof_bundle_v2(v3_out / "cells" / "T02_v3-full_v3-s0" / "proof-bundle-v2.zip")

    summary_md = (v3_out / "long_horizon_summary.md").read_text(encoding="utf-8")
    assert "## Dual Ablation Comparison" in summary_md
    assert "## Null-Hypothesis FDR Gate" in summary_md

    status_after = _run_cli(["evaluation/run_transfer_pilot_v3.py", "--status", "--out", str(v3_out)], timeout=30)
    assert status_after.returncode == 0, status_after.stderr
    after_doc = json.loads(status_after.stdout)
    assert after_doc["cohort_schema"] == "transfer-pilot/v3"
    assert after_doc["gate_passed"] is True
    assert after_doc["total_cells"] == 6


# ---------------------------------------------------------------------------
# 5. R2: Unified Tier-2 + Tier-3 long_horizon_eval (--offline-smoke & --live fail-closed)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not extra_available("analysis") or not sandbox.available(),
    reason="analysis extra and OS sandbox required",
)
def test_m7_long_horizon_eval_offline_smoke_and_live_fail_closed(tmp_path: Path):
    # --live without credentials/HTTPS fails closed with zero network traffic
    live_fail = _run_cli(
        [
            "scripts/run_long_horizon_eval.py",
            "--live",
            "--models", "qwen3.8-flash@http://remote.invalid/v1",
            "--allow-windows-lowil",
            "--out", str(tmp_path / "live_fail"),
        ],
        timeout=30,
    )
    assert live_fail.returncode != 0

    lh_out = tmp_path / "lh_smoke"
    proc = _run_cli(
        [
            "scripts/run_long_horizon_eval.py",
            "--offline-smoke",
            "--null-repeats", "1",
            "--cache-dir", str(tmp_path / "no_cache"),
            "--out", str(lh_out),
        ],
        timeout=420,
    )
    assert proc.returncode == 0, proc.stderr
    stdout_doc = json.loads(proc.stdout)
    assert stdout_doc["schema"] == "m7-long-horizon-eval/v1"
    assert stdout_doc["gate_passed"] is True
    assert stdout_doc["total_cells"] == 15

    report = json.loads((lh_out / "long_horizon_report.json").read_text(encoding="utf-8"))
    assert report["offline_zero_network"] is True
    assert report["historical_baseline"] is None
    assert report["proof_bundle_v2_audit"]["verify_rate"] == 1.0

    comp = report["ablation_comparison"]
    assert set(comp) == {"fixed_queue", "no_diagnostics", "full_v3"}
    assert comp["full_v3"]["revision_rate"] >= 0.67
    assert comp["full_v3"]["post_refutation_recovery"] >= 0.50
    assert comp["full_v3"]["post_refutation_recovery"] > comp["no_diagnostics"]["post_refutation_recovery"]
    assert comp["full_v3"]["post_refutation_recovery"] > comp["fixed_queue"]["post_refutation_recovery"]
    assert comp["full_v3"]["unknown_usage_tokens"] == 0
    assert comp["full_v3"]["action_contract_rejected_rate"] <= 0.02

    for arm in ("fixed_queue", "no_diagnostics", "full_v3"):
        arm_null = report["null_fdr_gate"]["per_arm"][arm]
        assert arm_null["null_false_discoveries"] == 0
        assert arm_null["false_discovery_rate"] <= 0.05

    # Non-mocked Proof Bundle v2 verification on Tier-3 procedural shifted cell
    lh01_res = _assert_real_proof_bundle_v2(
        lh_out / "cells" / "LH01_shifted_quadratic-full_v3-s0" / "proof-bundle-v2.zip"
    )
    assert lh01_res["diagnostic_count"] >= 1

    md_text = (lh_out / "long_horizon_summary.md").read_text(encoding="utf-8")
    assert "## Execution Conditions & Offline Simulation Boundaries" in md_text
    assert "## Live Multi-Model & Linux/WSL2 `strict_sandbox_v2` Entrypoints" in md_text
    assert "--require-strict-sandbox" in md_text
