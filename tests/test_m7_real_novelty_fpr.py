"""Tests for M7-M3 real novelty FPR calibration closure. Offline; zero network."""
from __future__ import annotations

import inspect
import json
import shutil
import subprocess
import sys
from pathlib import Path

from popper.core import read_json
from popper.quote_binding import passage_bound_to_fulltext
from popper.scoop_measure import _make_calibrated_llm, run, run_case

REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_CALIBRATION = REPO_ROOT / "tests" / "fixtures" / "scoop-real-calibration"
LEGACY_CONTROLLED = REPO_ROOT / "tests" / "fixtures" / "scoop-controlled"


def test_calibrated_corpus_manifest_and_fulltext_integrity():
    manifest = read_json(REAL_CALIBRATION / "manifest.json")
    assert manifest["schema"] == "scoop-real-calibration-1.0"
    assert manifest["corpus_version"] == "1.0"
    assert isinstance(manifest.get("provenance"), str) and manifest["provenance"]
    assert isinstance(manifest.get("boundary_notes"), str) and manifest["boundary_notes"]

    entries = manifest["cases"]
    assert len(entries) == 16
    distinct_dirs = {entry.get("case_dir", entry["id"]) for entry in entries}
    assert len(distinct_dirs) == 14

    cal_entries = [e for e in entries if e["llm_profile"] == "calibrated_text_evaluator"]
    adv_entries = [e for e in entries if e["llm_profile"] == "adversarial_partial"]
    assert len(cal_entries) == 14
    assert len(adv_entries) == 2

    neg_count = 0
    pos_count = 0
    for case_dir_name in distinct_dirs:
        cdir = REAL_CALIBRATION / case_dir_name
        gold = read_json(cdir / "gold.json")
        if gold["material_overlap"] is False:
            neg_count += 1
        else:
            pos_count += 1
        ft_files = list((cdir / "fulltext").glob("*.txt"))
        assert len(ft_files) >= 1
        for ft in ft_files:
            assert len(ft.read_text(encoding="utf-8").strip()) >= 300

    assert neg_count == 10
    assert pos_count == 4


def test_calibrated_evaluator_is_blind_to_gold_and_material_overlap(tmp_path):
    params = set(inspect.signature(_make_calibrated_llm).parameters)
    assert "gold" not in params
    assert "material_overlap" not in params

    src = REAL_CALIBRATION / "neg-01-conformal-vs-bayesian-ensemble"
    flipped = tmp_path / "flipped-neg-01"
    shutil.copytree(src, flipped)
    gold_path = flipped / "gold.json"
    gold = read_json(gold_path)
    gold["material_overlap"] = True
    gold_path.write_text(json.dumps(gold, indent=2), encoding="utf-8")

    orig_res = run_case(src, llm_profile="calibrated_text_evaluator",
                        work_dir=tmp_path / "run-orig")
    flip_res = run_case(flipped, llm_profile="calibrated_text_evaluator",
                        work_dir=tmp_path / "run-flip")

    assert orig_res["status"] == "completed"
    assert flip_res["status"] == "completed"
    assert orig_res["level"] == flip_res["level"]
    assert orig_res["label"] == flip_res["label"]
    assert orig_res["level"] >= 4


def test_run_case_calibrated_binds_fulltext_passages(tmp_path):
    neg_work = tmp_path / "neg-work"
    neg_res = run_case(
        REAL_CALIBRATION / "neg-03-dpsgd-vs-federated-split",
        llm_profile="calibrated_text_evaluator",
        work_dir=neg_work,
    )
    assert neg_res["status"] == "completed"
    assert neg_res["level"] >= 4
    assert neg_res["false_positive"] is False

    step5 = read_json(neg_work / "scoop" / "step5.json")
    assert step5["papers"] and step5["papers"][0]["access"] == "fulltext"
    passage = step5["papers"][0]["closest_passage"]
    ft_file = next((REAL_CALIBRATION / "neg-03-dpsgd-vs-federated-split" / "fulltext").glob("*.txt"))
    assert 20 <= len(passage.strip()) <= 300
    assert passage_bound_to_fulltext(passage, ft_file.read_text(encoding="utf-8"))

    pos_work = tmp_path / "pos-work"
    pos_res = run_case(
        REAL_CALIBRATION / "pos-01-split-conformal-shift",
        llm_profile="calibrated_text_evaluator",
        work_dir=pos_work,
    )
    assert pos_res["status"] == "completed"
    assert pos_res["level"] <= 3
    assert pos_res["true_positive"] is True


def test_calibration_run_reports_metrics_gate_and_markdown(tmp_path):
    out = tmp_path / "cal-out"
    report = run(REAL_CALIBRATION, out_dir=out)

    assert report["schema"] == "scoop-fpr-1.0"
    assert report["corpus_schema"] == "scoop-real-calibration-1.0"
    assert report["controlled_scoop_overlap_fpr"] is None
    assert isinstance(report["real_novelty_fpr"], float)
    assert report["real_novelty_fpr"] <= 0.10
    assert isinstance(report["positive_recall"], float)
    assert report["positive_recall"] >= 0.75
    assert isinstance(report["adversarial_scoop_overlap_fpr"], float)
    assert report["adversarial_scoop_overlap_fpr"] >= 0.90

    stats = report["corpus_stats"]
    assert stats["total_cases"] == 16
    assert stats["n_negative_calibration"] == 10
    assert stats["n_positive_calibration"] == 4
    assert stats["n_negative_adversarial"] == 2
    assert stats["provenance"]
    assert stats["boundary_notes"]

    gate = report["gate"]
    assert gate["real_novelty_fpr_max"] == 0.10
    assert gate["adversarial_scoop_overlap_fpr_min"] == 0.90
    assert gate["positive_recall_min"] == 0.75
    assert gate["passed"] is True
    assert report["pass"] is True

    json_path = out / "scoop_fpr_report.json"
    md_path = out / "scoop_fpr_report.md"
    assert json_path.is_file()
    assert md_path.is_file()
    md = md_path.read_text(encoding="utf-8")
    assert "## Gate Summary" in md
    assert "`real_novelty_fpr`" in md
    assert "`positive_recall`" in md
    assert "`adversarial_scoop_overlap_fpr`" in md
    assert "Offline Evaluator Boundary" in md


def test_cli_scoop_fpr_calibration_and_legacy_preservation(tmp_path):
    cal_out = tmp_path / "cli-cal"
    proc = subprocess.run(
        [
            sys.executable, "-m", "popper",
            "experiment", "evaluate", "scoop-fpr",
            str(REAL_CALIBRATION),
            "--out-dir", str(cal_out),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_report = json.loads(proc.stdout)
    assert cli_report["real_novelty_fpr"] is not None
    assert cli_report["real_novelty_fpr"] <= 0.10
    assert cli_report["gate"]["passed"] is True
    assert (cal_out / "scoop_fpr_report.json").is_file()
    assert (cal_out / "scoop_fpr_report.md").is_file()

    legacy_out = tmp_path / "cli-legacy"
    legacy_report = run(LEGACY_CONTROLLED, out_dir=legacy_out)
    assert legacy_report["real_novelty_fpr"] is None
    assert legacy_report["controlled_scoop_overlap_fpr"] == 0.0
    assert legacy_report["adversarial_scoop_overlap_fpr"] == 1.0
    assert legacy_report["pass"] is True
    assert not (legacy_out / "scoop_fpr_report.md").exists()
