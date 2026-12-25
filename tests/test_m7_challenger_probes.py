"""Challenger adversarial & boundary regression probes for M7 (Leap 4)."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from popper import sandbox
from popper.capabilities import extra_available
from popper.core import ProtocolError, initialize, read_json, write_json
from popper.quote_binding import passage_bound_to_fulltext
from popper.research.controller import ResearchController
from popper.research.diagnostics import load_diagnostics
from popper.research.long_horizon_benchmark import build_task_project
from popper.scoop_measure import _extract_bound_passage, run_case

REPO_ROOT = Path(__file__).resolve().parent.parent
CAL_CORPUS = REPO_ROOT / "tests" / "fixtures" / "scoop-real-calibration"


def test_calibrated_evaluator_gold_flip_blindness_all_positives(tmp_path: Path):
    for case_name in (
        "pos-01-split-conformal-shift",
        "pos-02-kv-cache-eviction-heavy-hitters",
        "pos-03-dual-holdout-one-shot-seal",
        "pos-04-spectral-laplacian-coarsening",
    ):
        src = CAL_CORPUS / case_name
        flipped = tmp_path / f"flip_{case_name}"
        shutil.copytree(src, flipped)
        gold_path = flipped / "gold.json"
        gold = read_json(gold_path)
        gold["material_overlap"] = False
        write_json(gold_path, gold)

        orig_res = run_case(src, llm_profile="calibrated_text_evaluator", work_dir=tmp_path / f"o_{case_name}")
        flip_res = run_case(flipped, llm_profile="calibrated_text_evaluator", work_dir=tmp_path / f"f_{case_name}")
        assert orig_res["level"] == flip_res["level"]
        assert orig_res["label"] == flip_res["label"]
        assert orig_res["status"] == flip_res["status"]


def test_extract_bound_passage_edge_cases():
    edge_texts = [
        "First sentence has unrelated words about graphs. Second unrelated sentence about trees. Tiny ok.",
        "Line1: foo,\n\nbar;\tbaz!\n\n\nNext... (x=1, y=2)? Yes! " + "word " * 15,
        "x" * 400,
        "token " * 100,
        "0123456789abcdefghij",
    ]
    for txt in edge_texts:
        passage = _extract_bound_passage(txt, "tiny ok token x")
        assert passage_bound_to_fulltext(passage, txt)

    with pytest.raises(ProtocolError):
        _extract_bound_passage("0123456789abcdefghi", "0123456789abcdefghi")


def test_calibrated_evaluator_does_not_double_count_title_into_false_positive(tmp_path: Path):
    """Same-problem/domain near-miss with distinct mechanism & insight must not score level <= 3."""
    case_dir = tmp_path / "near_miss_shared_domain"
    (case_dir / "fulltext").mkdir(parents=True)
    write_json(case_dir / "gold.json", {"material_overlap": False})
    write_json(case_dir / "candidate.json", {
        "title": "Clinical tabular uncertainty quantification under covariate shift",
        "core_mechanism": (
            "Reweight held-out conformal nonconformity residuals using likelihood-ratio "
            "density weights before weighted quantile selection"
        ),
        "falsification_prediction": (
            "Removing density-ratio weights reduces marginal coverage below 1 minus alpha "
            "under covariate shift"
        ),
    })
    fulltext = (
        "We investigate clinical tabular uncertainty quantification under covariate shift. "
        "Unlike conformal methods, we train a variational Bayesian neural network with variational posterior "
        "Gaussian mixture priors and Laplace Hessian curvature approximations at inference time. "
        "Our experiments on synthetic electronic health records demonstrate improved expected calibration error "
        "without any calibration split or nonconformity quantile thresholds."
    )
    write_json(case_dir / "papers.json", [{
        "doi": "10.probe/b1",
        "title": "Clinical tabular uncertainty quantification under covariate shift via Laplace Bayesian ensembles",
        "abstract": "We investigate clinical tabular uncertainty quantification under covariate shift using Laplace Bayesian ensembles.",
        "url": "https://probe.example/b1.pdf",
        "year": 2024,
    }])
    (case_dir / "fulltext" / "paper.txt").write_text(fulltext, encoding="utf-8")

    work = tmp_path / "work"
    res = run_case(case_dir, llm_profile="calibrated_text_evaluator", work_dir=work)
    step6 = read_json(work / "scoop" / "step6.json")
    axis_matches = step6["comparisons"][0]["axis_matches"]
    assert axis_matches["core_mechanism"] == "differ"
    assert axis_matches["key_insight"] == "differ"
    assert res["false_positive"] is False
    assert res["level"] >= 4


@pytest.mark.skipif(
    not extra_available("analysis") or not sandbox.available(),
    reason="analysis extra and OS sandbox required",
)
def test_planning_runtime_rejects_non_bool_allow_diagnostic_free_evolution(tmp_path: Path):
    proj = tmp_path / "proj"
    run_dir = tmp_path / "research"
    build_task_project("LH01_shifted_quadratic", proj, seed=0)
    initialize(proj)
    ResearchController.initialize(proj, run_dir, budget_cap=10)

    ctrl = ResearchController(run_dir)
    try:
        with pytest.raises(ProtocolError, match="bool"):
            ctrl.planning_runtime(session_id="bad-bool", allow_diagnostic_free_evolution="false")
    finally:
        ctrl.close()


@pytest.mark.skipif(
    not extra_available("analysis") or not sandbox.available(),
    reason="analysis extra and OS sandbox required",
)
def test_allow_diagnostic_free_evolution_preserves_noop_sandbox_and_v3_revise_guards(tmp_path: Path):
    proj = tmp_path / "proj"
    run_dir = tmp_path / "research"
    info = build_task_project("LH01_shifted_quadratic", proj, seed=0)
    initialize(proj)
    ResearchController.initialize(proj, run_dir, budget_cap=12)

    ctrl = ResearchController(run_dir)
    try:
        h1 = info["cand_ids"][0]
        h_unexec = info["cand_ids"][1]
        base_src = (proj / "model.py").read_text(encoding="utf-8")
        good_src = base_src.replace("return [1.0, x]", "return [1.0, x, x * x]")
        noop_src = base_src.replace("def basis(row):", "# comment-only\ndef basis(row):")

        rt = ctrl.planning_runtime(session_id="guards", max_experiments=4, allow_diagnostic_free_evolution=True)
        step0 = rt.apply_proposal(
            {"action": {"kind": "execute_candidate", "candidate_id": h1, "rationale": "init", "evidence_refs": []}, "assessment": None},
            step=0,
            sandboxed=True,
        )
        obs0 = step0["observation_id"]
        assert load_diagnostics(run_dir)
        ctx = rt.context(sandboxed=True)
        ver = ctrl.store.get("study", ctrl.manifest["study_id"])["state_version"]

        noop_act = {
            "kind": "evolve_hypothesis",
            "parent_hypothesis_id": h1,
            "mechanism": "Comment-only no-op",
            "applicability": "dev:slice:s9",
            "predictions": ["MAE drops"],
            "code_edits": [{"path": "model.py", "replacement": noop_src}],
            "rationale": "no-op probe",
            "evidence_refs": [obs0],
            "diagnostic_refs": [],
        }
        parsed_noop = rt._parse_proposal_action(noop_act, ctx)
        with pytest.raises(ProtocolError) as err_noop:
            ctrl.evolve_open_hypothesis(
                parsed_noop,
                expected_version=ver,
                sandboxed=True,
                allow_diagnostic_free_evolution=True,
            )
        assert err_noop.value.details == [{"path": "action.code_edits", "rule": "empty_code_change"}]

        good_act = {**noop_act, "code_edits": [{"path": "model.py", "replacement": good_src}]}
        parsed_good = rt._parse_proposal_action(good_act, ctx)
        with pytest.raises(ProtocolError):
            rt.apply_proposal({"action": good_act, "assessment": None}, step=1, trusted_local=True, sandboxed=False)
        with pytest.raises(ProtocolError):
            ctrl.evolve_open_hypothesis(
                parsed_good,
                expected_version=ver,
                sandboxed=False,
                allow_diagnostic_free_evolution=True,
            )

        rev_act = {
            "kind": "revise_hypothesis",
            "hypothesis_id": h_unexec,
            "mechanism": "Attempt revise in v3",
            "applicability": "dev:slice:s9",
            "predictions": ["MAE drops"],
            "rationale": "revise probe",
            "evidence_refs": [obs0],
        }
        parsed_rev = rt._parse_proposal_action(rev_act, ctx)
        with pytest.raises(ProtocolError) as err_rev:
            rt._validate_action(parsed_rev, ctx)
        assert err_rev.value.details == [{"path": "action.kind", "rule": "revise_disabled_in_v3"}]
    finally:
        ctrl.close()
