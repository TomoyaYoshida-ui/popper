"""Black-box acceptance & regression tests for M4-2 open code-level hypothesis evolution (research-runtime/v3)."""
from __future__ import annotations

import copy
import json
import math
import random
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from popper import sandbox
from popper.capabilities import extra_available
from popper.core import ProtocolError, canonical, digest, file_hash, initialize, read_json, write_json
from popper.model_budget import ModelRequestBudget
from popper.research.controller import ResearchController
from popper.research.diagnostics import load_diagnostics, partition_dev_rows
from popper.research.open_comparison import SCHEMA as OPEN_UNIT_V1_SCHEMA
from popper.research.project_adapter import OpenRegisteredProjectAdapter, project_adapter_for
from popper.research.runtime import ResearchRuntime
from popper.research.runtime_facade import OPEN_PLANNING_PROTOCOL, ScientificRuntime
from popper.research.runtime_protocol import action_tool_schemas, v3_action_tool_schemas
from popper.research.study_jobs import preview_study_action
from popper.transport.pydantic_planner import PydanticPlannerClient, _EvolveHypothesisTool

pytestmark = pytest.mark.skipif(
    not extra_available("analysis") or not sandbox.available(),
    reason="analysis extra and OS sandbox backend required for v3 open evolution tests",
)

SPLIT_POLICY = {"schema": "dev-diag-select/v1", "diag_ratio": 0.5, "seed": 20261224}

BASE_MODEL_SOURCE = '''"""Scalar-x nonlinear predictor for v3 open evolution tests."""
import argparse
import json
from pathlib import Path


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def predict_row(row, mode):
    x = row["x"]
    if mode == "zero":
        return 0.0
    # BUG: linear_partial omits shifted quadratic term x^2
    return 1.0 * x


def main():
    parser = argparse.ArgumentParser()
    for name in ("train", "input", "output", "config", "seed"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    cfg = load(args.config)
    mode = cfg["mode"]
    rows = load(args.input)
    preds = [{"id": r["id"], "prediction": float(predict_row(r, mode))} for r in rows]
    Path(args.output).write_text(json.dumps(preds, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
'''


def _build_v3_vector_project(
    project: Path,
    *,
    budget: int = 4,
    min_improvement: float = 0.05,
    multiplicity_penalty: dict | None = None,
    minimum_units: int = 16,
    fail_on_zero_baseline: bool = False,
) -> dict[str, Any]:
    """Create a research-runtime/v3 + open-unit-ci/v1 + mae-v1 project.

    True target: y = 1.0 * x + 4.0 * x^2 + small noise.
    The initial candidate (mode='linear_partial') omits x^2, causing large residual error
    concentrated on transport- rows where |x| is large.
    """
    project.mkdir(parents=True, exist_ok=True)
    (project / "model.py").write_text(BASE_MODEL_SOURCE, encoding="utf-8")

    rng = random.Random(20261224)
    groups: dict[str, str] = {}
    proto_features: dict[str, list[float]] = {}

    def make_rows(split: str, count: int, prefixes: list[str]) -> list[dict[str, Any]]:
        rows = []
        for i in range(count):
            prefix = prefixes[i % len(prefixes)]
            rid = f"{prefix}-{split}-{i}"
            # Large shifted |x| in transport/confirmation; small in diagnostic
            if prefix == "diagnostic":
                x = rng.uniform(-0.5, 0.5)
            else:
                x = (2.0 + rng.uniform(0.2, 1.2)) * (1 if i % 2 == 0 else -1)
            y = 1.0 * x + 4.0 * (x ** 2) + rng.gauss(0.0, 0.02)
            if fail_on_zero_baseline and abs(y) < 0.1:
                y += 1.0
            rows.append({"id": rid, "x": x, "y": y})
            groups[rid] = rid
            if split == "dev":
                proto_features[rid] = [x, abs(x), x ** 2]
        return rows

    write_json(project / "train.json", make_rows("train", 24, ["fitting"]))
    write_json(project / "dev.json", make_rows("dev", 40, ["diagnostic", "transport"]))
    write_json(project / "test.json", make_rows("test", 24, ["confirmation"]))
    write_json(project / "oracle-private.json", {"generator": "v3-open-evo-secret"})

    baseline = {"mode": "zero"}
    cand_v1 = {"mode": "linear_partial"}
    candidates = [cand_v1] + [{"mode": f"linear_alt_{i}"} for i in range(1, max(1, budget))]

    hid_base = "H-control-" + digest(baseline)[:12]
    hid_v1 = "H-" + digest({"index": 0, "config": cand_v1})[:16]

    registered = {
        digest(baseline): {"config": baseline, "hypothesis_id": hid_base, "is_baseline": True},
    }
    predictions: dict[str, Any] = {}
    contrasts: dict[str, Any] = {}
    for idx, cfg in enumerate(candidates):
        hid = "H-" + digest({"index": idx, "config": cfg})[:16]
        alt = f"H-equivalence-{idx}"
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
                "applicability": "Combined registered environments; excluded from candidate selection",
            },
            {
                "scope_id": "dev:slice:s7",
                "label": "Diagnostic environment A",
                "role": "diagnostic",
                "split": "dev",
                "applicability": "Registered diagnostic observations in environment A",
            },
            {
                "scope_id": "dev:slice:s9",
                "label": "Primary environment B",
                "role": "primary",
                "split": "dev",
                "applicability": "Registered primary observations in environment B",
            },
            {
                "scope_id": "confirmation",
                "label": "Independent environment B confirmation",
                "role": "primary",
                "split": "confirmation",
                "applicability": "Independent preregistered environment B observations",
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
        "name": "v3-open-evo",
        "objective": "Discover and verify f2 residual fix on open-unit-ci/v1.",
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
    return {
        "hid_base": hid_base,
        "hid_v1": hid_v1,
        "protocol": protocol,
        "spec": spec,
    }


def _evolve_payload(
    parent_hid: str,
    replacement: str,
    *,
    obs_refs: list[str],
    diag_refs: list[str],
    mechanism: str = "Include f2_shifted coefficient in predict_row",
    config_overrides: dict[str, Any] | None = None,
    original_sha256: str | None = None,
) -> dict[str, Any]:
    edit: dict[str, Any] = {"path": "model.py", "replacement": replacement}
    if original_sha256 is not None:
        edit["original_sha256"] = original_sha256
    action: dict[str, Any] = {
        "kind": "evolve_hypothesis",
        "parent_hypothesis_id": parent_hid,
        "mechanism": mechanism,
        "applicability": "dev:slice:s9",
        "predictions": ["MAE drops substantially on transport- slice when f2 is modeled."],
        "code_edits": [edit],
        "rationale": "Residual diagnostics implicate f2_shifted on transport- slice.",
        "evidence_refs": list(obs_refs),
        "diagnostic_refs": list(diag_refs),
    }
    if config_overrides is not None:
        action["config_overrides"] = config_overrides
    return {"action": action, "assessment": None}


def _dev_select_s9_mae(controller: ResearchController, hypothesis_id: str) -> float:
    obs = next(
        o
        for o in controller.store.list("observation")
        if o["hypothesis_id"] == hypothesis_id and o["scope"] == "dev:slice:s9"
    )
    folds = read_json(Path(obs["artifact_id"]).parent / "dev_folds.json")
    return next(s["mean"] for s in folds["dev_select"]["slices"] if s["slice_id"] == "s9")


# ---------------------------------------------------------------------------
# 1. Post-refutation v1 -> v2 recovery
# ---------------------------------------------------------------------------


def test_v3_post_refutation_v1_to_v2_recovery_and_diag_attribution(tmp_path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_vector_project(project)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=10)

    controller = ResearchController(run_dir)
    try:
        assert controller.uses_open_planning() is True
        assert controller.uses_registered_planning() is False
        assert isinstance(project_adapter_for(controller), OpenRegisteredProjectAdapter)

        runtime = controller.planning_runtime(session_id="evo-recovery", max_experiments=3)
        h1 = info["hid_v1"]

        # Step 0: execute faulty/shifted initial candidate v1
        step0 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Evaluate initial linear_partial candidate",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        obs1_id = step0["observation_id"]
        assert obs1_id.startswith("OBS-")

        # Confirm OBS-* and DIAG-* expose f2 error signal on dev_diag
        diags = load_diagnostics(run_dir)
        assert len(diags) == 1
        diag1 = diags[0]
        assert diag1["hypothesis_id"] == h1
        assert diag1["source_split"] == "dev_diag"
        assert diag1["feature_error_signals"]
        top_signal = diag1["feature_error_signals"][0]
        assert top_signal["feature_index"] == 2
        assert top_signal["feature_name"] == "x_sq"
        assert abs(top_signal["abs_error_corr"]) > 0.5

        ctx = runtime.context(sandboxed=True)
        assert ctx["planning_protocol"] == OPEN_PLANNING_PROTOCOL
        assert ctx["action_surface"]["evolve_hypothesis"]["allowed"] is True
        assert ctx["action_surface"]["revise_hypothesis"]["allowed"] is False
        assert diag1["diag_id"] in ctx["action_surface"]["evolve_hypothesis"]["available_diagnostic_refs"]

        mae_v1 = _dev_select_s9_mae(controller, h1)
        assert mae_v1 > 10.0

        # Step 1: evolve v2 adding x^2 term (3.6 * x^2)
        v2_code = BASE_MODEL_SOURCE.replace(
            "    # BUG: linear_partial omits shifted quadratic term x^2\n    return 1.0 * x",
            "    # Fixed: include shifted quadratic term x^2\n    return 1.0 * x + 3.6 * (x ** 2)",
        )
        assert v2_code != BASE_MODEL_SOURCE
        step1 = runtime.apply_proposal(
            _evolve_payload(h1, v2_code, obs_refs=[obs1_id], diag_refs=[diag1["diag_id"]]),
            step=1,
            sandboxed=True,
        )
        h2 = step1["child_hypothesis_id"]
        rev2 = step1["revision_id"]
        assert h2.startswith("H-evo-")
        assert rev2.startswith("REV-")
        assert step1["observation_id"].startswith("OBS-")

        mae_v2 = _dev_select_s9_mae(controller, h2)
        drop_ratio = (mae_v1 - mae_v2) / mae_v1
        assert drop_ratio >= 0.70, f"Expected >=70% dev_select MAE drop, got {drop_ratio:.3f} ({mae_v1} -> {mae_v2})"

        # Verify judgment and ResearchStore replay integrity
        h2_judgments = [
            j for j in controller.store.list("judgment") if j["hypothesis_id"] == h2 and j["scope"] == "dev:slice:s9"
        ]
        assert len(h2_judgments) == 1
        assert h2_judgments[0]["new_judgment"] == "supported"
        assert controller.store.verify()["ok"] is True
    finally:
        controller.close()


# ---------------------------------------------------------------------------
# 2. Empty diff rejection (changed_statement_lines == 0)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "variant_name,mutator",
    [
        (
            "comment_only",
            lambda src: src.replace(
                "    # BUG: linear_partial omits shifted quadratic term x^2",
                "    # BUG: linear_partial omits shifted quadratic term x^2 (comment only)",
            ),
        ),
        (
            "docstring_only",
            lambda src: src.replace(
                "def predict_row(row, mode):",
                'def predict_row(row, mode):\n    """Docstring-only addition."""',
            ),
        ),
        (
            "whitespace_only",
            lambda src: src.replace("return 1.0 * x", "return   1.0  *  x\n\n"),
        ),
        (
            "duplicate_of_parent",
            lambda src: src,
        ),
    ],
)
def test_v3_empty_diff_rejection_consumes_zero_designs_and_zero_budget(tmp_path, variant_name, mutator):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_vector_project(project)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=10)

    controller = ResearchController(run_dir)
    try:
        runtime = controller.planning_runtime(session_id=f"empty-{variant_name}", max_experiments=3)
        h1 = info["hid_v1"]
        step0 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Run initial candidate",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        diag_id = load_diagnostics(run_dir)[0]["diag_id"]
        obs_id = step0["observation_id"]

        designs_before = len(controller.store.list("design"))
        hyps_before = len(controller.store.list("hypothesis"))
        rem_before = runtime._remaining_experiments()
        expected_ver = controller.store.get("study", controller.manifest["study_id"])["state_version"]

        bad_code = mutator(BASE_MODEL_SOURCE)
        payload = _evolve_payload(h1, bad_code, obs_refs=[obs_id], diag_refs=[diag_id])

        # _validate_action rejects with rule='empty_code_change'
        ctx = runtime.context(sandboxed=True)
        parsed = runtime._parse_proposal_action(payload["action"], ctx)
        with pytest.raises(ProtocolError) as val_err:
            runtime._validate_action(parsed, ctx)
        assert getattr(val_err.value, "details", None) == [
            {"path": "action.code_edits", "rule": "empty_code_change"}
        ]

        # controller.evolve_open_hypothesis also rejects before mutating store or budget
        with pytest.raises(ProtocolError) as ctrl_err:
            controller.evolve_open_hypothesis(parsed, expected_version=expected_ver, sandboxed=True)
        assert getattr(ctrl_err.value, "details", None) == [
            {"path": "action.code_edits", "rule": "empty_code_change"}
        ]

        assert len(controller.store.list("design")) == designs_before
        assert len(controller.store.list("hypothesis")) == hyps_before
        assert runtime._remaining_experiments() == rem_before
    finally:
        controller.close()


def test_v3_revert_to_baseline_after_child_evolution_rejected_as_empty_change(tmp_path):
    """Reverting an evolved child back to baseline code has changed_statement_lines == 0 vs baseline."""
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_vector_project(project)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=10)

    controller = ResearchController(run_dir)
    try:
        runtime = controller.planning_runtime(session_id="revert-check", max_experiments=4)
        h1 = info["hid_v1"]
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
        v2_code = BASE_MODEL_SOURCE.replace(
            "return 1.0 * x",
            "return 1.0 * x + 3.0 * (x ** 2)",
        )
        step1 = runtime.apply_proposal(
            _evolve_payload(h1, v2_code, obs_refs=[step0["observation_id"]], diag_refs=[diag1]),
            step=1,
            sandboxed=True,
        )
        h2 = step1["child_hypothesis_id"]
        diag2 = next(d["diag_id"] for d in load_diagnostics(run_dir) if d["hypothesis_id"] == h2)
        revert_payload = _evolve_payload(
            h2, BASE_MODEL_SOURCE, obs_refs=[step1["observation_id"]], diag_refs=[diag2]
        )
        ctx = runtime.context(sandboxed=True)
        parsed = runtime._parse_proposal_action(revert_payload["action"], ctx)
        with pytest.raises(ProtocolError) as err:
            runtime._validate_action(parsed, ctx)
        assert getattr(err.value, "details", None) == [
            {"path": "action.code_edits", "rule": "empty_code_change"}
        ]
    finally:
        controller.close()


# ---------------------------------------------------------------------------
# 3. Missing / invalid DIAG-* rejection
# ---------------------------------------------------------------------------


def test_v3_missing_or_unknown_diagnostic_refs_rejected(tmp_path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_vector_project(project)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=10)

    controller = ResearchController(run_dir)
    try:
        runtime = controller.planning_runtime(session_id="diag-req", max_experiments=3)
        h1 = info["hid_v1"]
        step0 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Run v1",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        obs_id = step0["observation_id"]
        v2_code = BASE_MODEL_SOURCE.replace(
            "return 1.0 * x",
            "return 1.0 * x + 4.0 * (x ** 2)",
        )
        ctx = runtime.context(sandboxed=True)
        expected_ver = controller.store.get("study", controller.manifest["study_id"])["state_version"]
        designs_before = len(controller.store.list("design"))

        # (a) Empty diagnostic_refs when DIAG-* exists for parent
        missing_payload = _evolve_payload(h1, v2_code, obs_refs=[obs_id], diag_refs=[])
        parsed_missing = runtime._parse_proposal_action(missing_payload["action"], ctx)
        with pytest.raises(ProtocolError) as err_missing:
            runtime._validate_action(parsed_missing, ctx)
        assert getattr(err_missing.value, "details", None) == [
            {"path": "action.diagnostic_refs", "rule": "diagnostic_ref_required"}
        ]
        with pytest.raises(ProtocolError) as ctrl_missing:
            controller.evolve_open_hypothesis(parsed_missing, expected_version=expected_ver, sandboxed=True)
        assert getattr(ctrl_missing.value, "details", None) == [
            {"path": "action.diagnostic_refs", "rule": "diagnostic_ref_required"}
        ]

        # (b) Unknown DIAG-* ID
        unknown_payload = _evolve_payload(h1, v2_code, obs_refs=[obs_id], diag_refs=["DIAG-0000000000000000"])
        parsed_unknown = runtime._parse_proposal_action(unknown_payload["action"], ctx)
        with pytest.raises(ProtocolError) as err_unknown:
            runtime._validate_action(parsed_unknown, ctx)
        assert getattr(err_unknown.value, "details", None) == [
            {"path": "action.diagnostic_refs", "rule": "unknown_diagnostic"}
        ]
        with pytest.raises(ProtocolError) as ctrl_unknown:
            controller.evolve_open_hypothesis(parsed_unknown, expected_version=expected_ver, sandboxed=True)
        assert getattr(ctrl_unknown.value, "details", None) == [
            {"path": "action.diagnostic_refs", "rule": "unknown_diagnostic"}
        ]

        assert len(controller.store.list("design")) == designs_before
    finally:
        controller.close()


# ---------------------------------------------------------------------------
# 4. Multi-generation v1 -> v2 -> v3 lineage, hydration & single confirmation
# ---------------------------------------------------------------------------


def test_v3_multi_generation_lineage_hydration_and_confirm(tmp_path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_vector_project(project, budget=5)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=12)
    manifest_sha_before = file_hash(run_dir / "research.json")

    controller = ResearchController(run_dir)
    try:
        runtime = controller.planning_runtime(session_id="lineage", max_experiments=4)
        h1 = info["hid_v1"]
        step0 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Run v1",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        diag1 = next(d["diag_id"] for d in load_diagnostics(run_dir) if d["hypothesis_id"] == h1)

        # v1 -> v2 (H-evo-1)
        v2_code = BASE_MODEL_SOURCE.replace(
            "return 1.0 * x",
            "return 1.0 * x + 2.5 * (x ** 2)",
        )
        step1 = runtime.apply_proposal(
            _evolve_payload(h1, v2_code, obs_refs=[step0["observation_id"]], diag_refs=[diag1]),
            step=1,
            sandboxed=True,
        )
        h_evo1 = step1["child_hypothesis_id"]
        rev_evo1 = step1["revision_id"]
        diag2 = next(d["diag_id"] for d in load_diagnostics(run_dir) if d["hypothesis_id"] == h_evo1)

        # v2 -> v3 (H-evo-2)
        v3_code = v2_code.replace(
            "return 1.0 * x + 2.5 * (x ** 2)",
            "return 1.0 * x + 4.0 * (x ** 2)",
        )
        step2 = runtime.apply_proposal(
            _evolve_payload(h_evo1, v3_code, obs_refs=[step1["observation_id"]], diag_refs=[diag2]),
            step=2,
            sandboxed=True,
        )
        h_evo2 = step2["child_hypothesis_id"]
        rev_evo2 = step2["revision_id"]

        # Verify parent_revision chain and cross-hypothesis guard on implement()
        rev2_manifest = controller.revisions.verify(rev_evo2)
        assert rev2_manifest["identity"]["parent_revision_id"] == rev_evo1
        class _DummyHarness:
            name = "dummy"
            @staticmethod
            def propose_revision(*_args, **_kwargs):
                return {"rationale": "x", "edits": []}
        unexecuted_hid = controller.manifest["candidate_hypothesis_ids"][1]
        prev_harness = controller.harness
        controller.harness = _DummyHarness()
        try:
            with pytest.raises(ProtocolError, match="同一 hypothesis/design"):
                controller.implement(unexecuted_hid, parent_revision_id=rev_evo1)
        finally:
            controller.harness = prev_harness

        runtime.apply_proposal(
            {
                "action": {
                    "kind": "stop_planning",
                    "rationale": "Select best evolved revision",
                    "evidence_refs": [step2["observation_id"]],
                },
                "assessment": None,
            },
            step=3,
            sandboxed=True,
        )
    finally:
        controller.close()

    # Reopen ResearchController(run_dir): research.json SHA-256 unchanged, children hydrate!
    assert file_hash(run_dir / "research.json") == manifest_sha_before
    reopened = ResearchController(run_dir)
    try:
        assert h_evo1 in reopened.manifest["candidate_hypothesis_ids"]
        assert h_evo2 in reopened.manifest["candidate_hypothesis_ids"]
        assert reopened.manifest["configs"][h_evo2]["_revision_id"] == rev_evo2

        expected_run_id = "RUN-" + digest({"revision_id": rev_evo2, "split": "dev"})[:24]
        evo2_run = reopened.store.get("run", expected_run_id)
        assert evo2_run is not None
        assert evo2_run["revision_id"] == rev_evo2
        assert evo2_run["status"] == "succeeded"

        # ScientificRuntime.open_registered(profile='v3') succeeds
        sci = ScientificRuntime.open_registered(run_dir, profile="v3")
        sci.close()

        # Freeze confirmation selection, then verify preview_study_action("confirm") works for evolved H-evo-*
        reopened.prepare_registered_selection()
        preview = preview_study_action(run_dir, "confirm")
        assert preview["action"] == "confirm"
        assert preview["selected_hypothesis_id"] == h_evo2

        # Confirm via Worker on test once using open-unit-ci/v1
        confirmed = reopened.confirm(sandboxed=True)
        assert confirmed["phase"] == "concluded"
        assert confirmed["claims"][0]["hypothesis_id"] == h_evo2
        assert confirmed["claims"][0]["status"] == "supported_in_scope"

        confirm_run = reopened.store.get("run", f"RUN-confirm-candidate-{h_evo2}")
        assert confirm_run is not None
        assert confirm_run["revision_id"] == rev_evo2
        assert confirm_run["status"] == "succeeded"

        # open-unit-ci/v1 comparison artifact recorded
        conf_judgments = [
            j
            for j in reopened.store.list("judgment")
            if j["hypothesis_id"] == h_evo2 and j["scope"] == "confirmation"
        ]
        assert len(conf_judgments) == 1
        assert conf_judgments[0]["comparison_artifact"]["comparison_schema"] == OPEN_UNIT_V1_SCHEMA
        assert reopened.store.verify()["ok"] is True

        # Second confirm is idempotent and does not consume test twice
        runs_before = len(reopened.store.list("run"))
        assert reopened.confirm(sandboxed=True)["claims"] == confirmed["claims"]
        assert len(reopened.store.list("run")) == runs_before
    finally:
        reopened.close()

    # ScientificRuntime.open_registered(..., profile='v3') rejects a v1 project
    v1_proj = tmp_path / "v1_project"
    v1_run = tmp_path / "v1_research"
    shutil.copytree(
        Path(__file__).resolve().parents[1] / "examples" / "quadratic",
        v1_proj,
        ignore=shutil.ignore_patterns(".popper", "__pycache__"),
    )
    initialize(v1_proj)
    ResearchController.initialize(v1_proj, v1_run, budget_cap=6)
    with pytest.raises(ProtocolError, match="research-runtime/v3"):
        ScientificRuntime.open_registered(v1_run, profile="v3")


# ---------------------------------------------------------------------------
# 5. Pre-validation repair retry, crash recovery, failed-run budget,
#    synthesis_reserve_steps, and wire schema checks
# ---------------------------------------------------------------------------


class _SSEHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        req = json.loads(self.rfile.read(length))
        self.server.bodies.append(req)
        idx = len(self.server.bodies) - 1
        tool_name, payload = self.server.policy(req, idx)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        raw_args = canonical(payload)
        frames = [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": f"call-v3-{idx}",
                                    "type": "function",
                                    "function": {"name": tool_name, "arguments": raw_args},
                                }
                            ],
                        },
                        "finish_reason": None,
                    }
                ]
            },
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32}},
        ]
        base = {"id": f"chatcmpl-v3-{idx}", "object": "chat.completion.chunk", "created": 1, "model": "v3-test"}
        for f in frames:
            self.wfile.write(("data: " + json.dumps({**base, **f}) + "\n\n").encode("utf-8"))
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def _last_user_context(messages: list[dict[str, Any]]) -> dict[str, Any]:
    for m in reversed(messages):
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            return json.loads(m["content"])
    raise AssertionError("No user context in request")


def _last_tool_msg(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    for m in reversed(messages):
        if m.get("role") == "tool" and isinstance(m.get("content"), str):
            try:
                parsed, _ = json.JSONDecoder().raw_decode(m["content"])
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                pass
    return None


def test_v3_prevalidation_repair_retry_and_synthesis_reserve_steps(tmp_path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_vector_project(project, budget=2)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=10)

    v2_code = BASE_MODEL_SOURCE.replace(
        "return 1.0 * x",
        "return 1.0 * x + 4.0 * (x ** 2)",
    )

    def sse_policy(req: dict[str, Any], _idx: int) -> tuple[str, dict[str, Any]]:
        ctx = _last_user_context(req["messages"])
        h1 = info["hid_v1"]
        cands = {c["hypothesis_id"]: c for c in ctx["candidates"]}
        if not cands[h1]["executed"]:
            return (
                "execute_candidate",
                {
                    "action": {
                        "kind": "execute_candidate",
                        "candidate_id": h1,
                        "rationale": "Run initial candidate",
                        "evidence_refs": [],
                    },
                    "assessment": None,
                },
            )
        if ctx["remaining_experiments"] > 0:
            feedback = _last_tool_msg(req["messages"])
            obs_ref = ctx["action_surface"]["evolve_hypothesis"]["available_evidence_refs"][0]
            if feedback is None:
                # Attempt 1: send empty-diff EvolveHypothesis (missing code change) -> triggers _validate_action retry
                return (
                    "evolve_hypothesis",
                    _evolve_payload(h1, BASE_MODEL_SOURCE, obs_refs=[obs_ref], diag_refs=[]),
                )
            # Attempt 2: repair using diagnostic_refs & substantive edit
            diag_ref = feedback["available_diagnostic_refs"][0]
            return (
                "evolve_hypothesis",
                _evolve_payload(h1, v2_code, obs_refs=[obs_ref], diag_refs=[diag_ref]),
            )
        # remaining_experiments == 0 -> synthesis_reserve_steps=1 grants this stop turn!
        obs_refs = ctx["action_surface"]["evolve_hypothesis"]["available_evidence_refs"]
        return (
            "stop_planning",
            {
                "action": {
                    "kind": "stop_planning",
                    "rationale": "Synthesis reserve turn after experiment budget exhausted.",
                    "evidence_refs": obs_refs[:1],
                },
                "assessment": None,
            },
        )

    server = ThreadingHTTPServer(("127.0.0.1", 0), _SSEHandler)
    server.daemon_threads = True
    server.bodies = []
    server.policy = sse_policy
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()

    controller = ResearchController(run_dir)
    budget = ModelRequestBudget(
        tmp_path / "budget.sqlite",
        global_tokens=1_000_000,
        global_calls=100,
        scope="v3-repair",
        scope_tokens=500_000,
        scope_calls=50,
    )
    try:
        runtime = controller.planning_runtime(session_id="v3-sse", max_experiments=2)
        assert runtime.synthesis_reserve_steps == 1
        client = PydanticPlannerClient(
            f"http://127.0.0.1:{server.server_port}/v1",
            "local-v3-model",
            api_key="synthetic-key",
            request_budget=budget,
            diagnostics_dir=tmp_path / "diag_http",
        )
        res = runtime.run(client, sandboxed=True)
        assert res["planner"] == {"status": "stopped", "reason": "agent_stop"}
        rejected = runtime.records("model_response_rejected")
        assert len(rejected) == 1
        assert rejected[0]["body"]["action_kind"] == "evolve_hypothesis"
        assert rejected[0]["body"]["details"] == [
            {"path": "action.diagnostic_refs", "rule": "diagnostic_ref_required"}
        ]
        # Verify v3 wire tools exclude revise_hypothesis and include evolve_hypothesis
        sent_tools = [t["function"]["name"] for t in server.bodies[0]["tools"]]
        assert set(sent_tools) == {"execute_candidate", "evolve_hypothesis", "stop_planning"}
        assert res["integrity"]["ok"] is True
    finally:
        budget.close()
        controller.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_v3_crash_recovery_mid_evolve_hypothesis(tmp_path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_vector_project(project, budget=3)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=10)

    controller = ResearchController(run_dir)
    try:
        runtime = controller.planning_runtime(session_id="crash-rec", max_experiments=3)
        h1 = info["hid_v1"]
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
        v2_code = BASE_MODEL_SOURCE.replace(
            "return 1.0 * x",
            "return 1.0 * x + 4.0 * (x ** 2)",
        )
        evo_payload = _evolve_payload(h1, v2_code, obs_refs=[step0["observation_id"]], diag_refs=[diag1])

        orig_write = runtime._write

        def crash_on_action_completed(kind, key, body):
            if kind == "action_completed" and key == 1:
                raise RuntimeError("Simulated crash between response_received and action_completed")
            return orig_write(kind, key, body)

        with patch.object(runtime, "_write", side_effect=crash_on_action_completed):
            with pytest.raises(RuntimeError, match="Simulated crash"):
                runtime.apply_proposal(evo_payload, step=1, sandboxed=True)

        runs_after_crash = len(controller.store.list("run"))
        designs_after_crash = len(controller.store.list("design"))
        hyps_after_crash = len(controller.store.list("hypothesis"))
        rem_after_crash = runtime._remaining_experiments()
    finally:
        controller.close()

    # Reopen and resume step=1 with same payload -> clean idempotent recovery, no double charge!
    reopened = ResearchController(run_dir)
    try:
        runtime2 = reopened.planning_runtime(session_id="crash-rec", max_experiments=3)
        recovered = runtime2.apply_proposal(evo_payload, step=1, sandboxed=True)
        assert recovered["observation_id"].startswith("OBS-")
        assert len(reopened.store.list("run")) == runs_after_crash
        assert len(reopened.store.list("design")) == designs_after_crash
        assert len(reopened.store.list("hypothesis")) == hyps_after_crash
        assert runtime2._remaining_experiments() == rem_after_crash
        assert reopened.store.verify()["ok"] is True
    finally:
        reopened.close()


def test_v3_failed_evolution_consumes_budget_and_emits_failure_diag(tmp_path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_vector_project(project, budget=2)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=10)

    controller = ResearchController(run_dir)
    try:
        runtime = controller.planning_runtime(
            session_id="fail-budget", max_experiments=2, max_engineering_retries=0
        )
        h1 = info["hid_v1"]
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
        assert runtime._remaining_experiments() == 1
        diag1 = load_diagnostics(run_dir)[0]["diag_id"]

        failing_code = BASE_MODEL_SOURCE.replace(
            "    mode = cfg[\"mode\"]",
            '    raise RuntimeError("synthetic child crash")',
        )
        step1 = runtime.apply_proposal(
            _evolve_payload(h1, failing_code, obs_refs=[step0["observation_id"]], diag_refs=[diag1]),
            step=1,
            sandboxed=True,
        )
        assert step1["execution_status"] == "implementation_failed"
        assert step1["observation_id"] is None
        assert runtime._remaining_experiments() == 0

        diags = load_diagnostics(run_dir)
        fail_diag = next((d for d in diags if d["hypothesis_id"] == step1["child_hypothesis_id"]), None)
        assert fail_diag is not None
        assert fail_diag["execution_failure_mode"] is not None
        assert fail_diag["execution_failure_mode"]["error_type"]
    finally:
        controller.close()


def test_v3_wire_schemas_have_no_backslash_s_pattern_and_strict_extra_forbid():
    def walk_schemas(node: Any, path: str = "$") -> None:
        if isinstance(node, dict):
            if "pattern" in node:
                assert "\\S" not in str(node["pattern"]), f"Found forbidden \\S pattern at {path}: {node['pattern']}"
            if node.get("type") == "object" and "properties" in node:
                assert node.get("additionalProperties") is False, f"Missing extra=forbid at {path}"
            for k, v in node.items():
                walk_schemas(v, f"{path}.{k}")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                walk_schemas(item, f"{path}[{idx}]")

    v3_schemas = v3_action_tool_schemas()
    assert set(v3_schemas) == {"execute_candidate", "evolve_hypothesis", "stop_planning"}
    assert "revise_hypothesis" not in v3_schemas
    assert v3_schemas == action_tool_schemas(protocol="research-runtime/v3")
    walk_schemas(v3_schemas, "v3_action_tool_schemas")

    v1_schemas = action_tool_schemas(protocol="research-runtime/v1")
    assert set(v1_schemas) == {"execute_candidate", "revise_hypothesis", "stop_planning"}
    assert "evolve_hypothesis" not in v1_schemas

    inlined_evo_schema = _EvolveHypothesisTool.__get_pydantic_json_schema__(None, None)
    assert "$defs" not in json.dumps(inlined_evo_schema)
    walk_schemas(inlined_evo_schema, "_EvolveHypothesisTool")


@pytest.mark.parametrize(
    "bad_override",
    [
        {"params": {"_revision_id": "REV-evil"}},
        {"params": {"_secret_flag": True}},
        {"items": [{"_hidden": 1}]},
    ],
)
def test_v3_nested_private_keys_in_config_overrides_rejected(tmp_path, bad_override):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_vector_project(project, budget=2)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=10)

    controller = ResearchController(run_dir)
    try:
        adapter = project_adapter_for(controller)
        runtime = controller.planning_runtime(session_id="nested-priv", max_experiments=2)
        h1 = info["hid_v1"]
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
        v2_code = BASE_MODEL_SOURCE.replace(
            "return 1.0 * x",
            "return 1.0 * x + 4.0 * (x ** 2)",
        )
        payload = _evolve_payload(
            h1,
            v2_code,
            obs_refs=[step0["observation_id"]],
            diag_refs=[diag1],
            config_overrides=bad_override,
        )
        ctx = runtime.context(sandboxed=True)
        parsed = runtime._parse_proposal_action(payload["action"], ctx)

        with pytest.raises(ProtocolError) as rt_err:
            runtime._validate_action(parsed, ctx)
        assert getattr(rt_err.value, "details", None) == [
            {"path": "action.config_overrides", "rule": "forbidden_config_key"}
        ]

        parent_files = {
            "model.py": {
                "sha256": file_hash(project / "model.py"),
                "content": BASE_MODEL_SOURCE,
            }
        }
        with pytest.raises(ProtocolError) as ad_err:
            adapter.validate_evolution_proposal(
                parsed, parent_files=parent_files, parent_config={"mode": "linear_partial"}
            )
        assert getattr(ad_err.value, "details", None) == [
            {"path": "action.config_overrides", "rule": "forbidden_config_key"}
        ]
    finally:
        controller.close()


def test_v3_context_projects_bounded_editable_code_files_only(tmp_path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    _build_v3_vector_project(project, budget=2)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=6)
    controller = ResearchController(run_dir)
    try:
        runtime = controller.planning_runtime(session_id="v3-code-ctx", max_experiments=2)
        ctx = runtime.context(sandboxed=True)
        files = ctx.get("editable_code_files")
        assert isinstance(files, list) and len(files) == 1
        entry = files[0]
        assert entry["path"] == "model.py"
        assert entry["sha256"] == file_hash(project / "model.py")
        assert "def predict_row" in entry["content"]
        assert entry["truncated"] is False
        serialized = json.dumps(files)
        assert "v3-open-evo-secret" not in serialized
        assert "confirmation" not in serialized
    finally:
        controller.close()


def test_v3_crlf_replacement_normalizes_newlines_and_matches_trace_line_numbers(tmp_path):
    """Regression: CRLF in model replacement must not double-blank lines on Windows and trigger UnexecutedRevision."""
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_vector_project(project, budget=2)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=8)
    controller = ResearchController(run_dir)
    try:
        h1 = info["hid_v1"]
        runtime = controller.planning_runtime(session_id="v3-crlf", max_experiments=2)
        step0 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Evaluate initial candidate before CRLF evolution.",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        diags = load_diagnostics(run_dir)
        diag_id = diags[0]["diag_id"]
        crlf_code = BASE_MODEL_SOURCE.replace(
            "    return 1.0 * x",
            "    return 1.0 * x + 4.0 * (x ** 2)",
        ).replace("\n", "\r\n")
        payload = _evolve_payload(
            h1,
            crlf_code,
            obs_refs=[step0["observation_id"]],
            diag_refs=[diag_id],
        )
        result = runtime.apply_proposal(payload, step=1, sandboxed=True)
        h2 = result["child_hypothesis_id"]
        assert h2.startswith("H-evo-")
        rev_file = run_dir / "revisions" / result["revision_id"] / "code" / "model.py"
        assert b"\r\r\n" not in rev_file.read_bytes()
        assert b"\r\n" not in rev_file.read_bytes()
        assert _dev_select_s9_mae(controller, h2) < 0.5
    finally:
        controller.close()


# ---------------------------------------------------------------------------
# M7.5 search_replace CodeEditProposal & RevisionStore unit tests
# ---------------------------------------------------------------------------


def test_code_edit_proposal_schema_search_replace_and_backward_compat():
    from popper.research.runtime_protocol import (
        CodeEditProposal,
        SearchReplaceEdit,
        parse_action,
    )

    # 1. search_replace payload parses cleanly (including empty new_text deletion)
    sr_action = parse_action(
        {
            "kind": "evolve_hypothesis",
            "parent_hypothesis_id": "H-parent",
            "mechanism": "Add quadratic term via search_replace",
            "applicability": "dev:slice:s9",
            "predictions": ["MAE drops"],
            "code_edits": [
                {
                    "path": "model.py",
                    "edits": [
                        {"old_text": "return 1.0 * x", "new_text": "return 1.0 * x + 4.0 * (x ** 2)"},
                        {"old_text": "# BUG: linear_partial omits shifted quadratic term x^2\n", "new_text": ""},
                    ],
                }
            ],
            "rationale": "Targeted patch avoids whole-file JSON escaping issues.",
            "evidence_refs": ["OBS-1"],
            "diagnostic_refs": ["DIAG-1"],
        },
        allow_evolve=True,
    )
    assert len(sr_action.code_edits) == 1
    assert sr_action.code_edits[0].replacement is None
    assert sr_action.code_edits[0].edits == [
        SearchReplaceEdit(old_text="return 1.0 * x", new_text="return 1.0 * x + 4.0 * (x ** 2)"),
        SearchReplaceEdit(old_text="# BUG: linear_partial omits shifted quadratic term x^2\n", new_text=""),
    ]

    # 2. Backward-compatible whole-file replacement still parses cleanly
    wf_action = parse_action(
        {
            "kind": "evolve_hypothesis",
            "parent_hypothesis_id": "H-parent",
            "mechanism": "Full file replacement",
            "applicability": "dev:slice:s9",
            "predictions": ["MAE drops"],
            "code_edits": [{"path": "model.py", "replacement": BASE_MODEL_SOURCE}],
            "rationale": "Legacy whole-file replacement.",
            "evidence_refs": ["OBS-1"],
        },
        allow_evolve=True,
    )
    assert wf_action.code_edits[0].edits is None
    assert wf_action.code_edits[0].replacement == BASE_MODEL_SOURCE

    # 3. Providing both edits and replacement is rejected
    with pytest.raises(ProtocolError):
        parse_action(
            {
                "kind": "evolve_hypothesis",
                "parent_hypothesis_id": "H-parent",
                "mechanism": "Ambiguous",
                "applicability": "dev:slice:s9",
                "predictions": ["MAE drops"],
                "code_edits": [
                    {
                        "path": "model.py",
                        "replacement": BASE_MODEL_SOURCE,
                        "edits": [{"old_text": "return 1.0 * x", "new_text": "return 2.0 * x"}],
                    }
                ],
                "rationale": "Both modes supplied.",
                "evidence_refs": ["OBS-1"],
            },
            allow_evolve=True,
        )

    # 4. Providing neither edits nor replacement is rejected
    with pytest.raises(ProtocolError):
        parse_action(
            {
                "kind": "evolve_hypothesis",
                "parent_hypothesis_id": "H-parent",
                "mechanism": "Empty",
                "applicability": "dev:slice:s9",
                "predictions": ["MAE drops"],
                "code_edits": [{"path": "model.py"}],
                "rationale": "Neither mode supplied.",
                "evidence_refs": ["OBS-1"],
            },
            allow_evolve=True,
        )

    # 5. Empty edits list or blank old_text is rejected
    with pytest.raises(ProtocolError):
        parse_action(
            {
                "kind": "evolve_hypothesis",
                "parent_hypothesis_id": "H-parent",
                "mechanism": "Empty list",
                "applicability": "dev:slice:s9",
                "predictions": ["MAE drops"],
                "code_edits": [{"path": "model.py", "edits": []}],
                "rationale": "Empty edits.",
                "evidence_refs": ["OBS-1"],
            },
            allow_evolve=True,
        )

    assert isinstance(CodeEditProposal(path="model.py", edits=[SearchReplaceEdit(old_text="x", new_text="y")]), CodeEditProposal)


def test_revisions_search_replace_crlf_equivalence_and_errors(tmp_path):
    from popper.research.revisions import (
        CodeEdit,
        RevisionStore,
        apply_search_replace,
        resolve_code_edit_replacement,
    )

    # 1. CRLF normalization in both source and hunks
    crlf_src = BASE_MODEL_SOURCE.replace("\n", "\r\n")
    patched = apply_search_replace(
        crlf_src,
        [
            {
                "old_text": "    # BUG: linear_partial omits shifted quadratic term x^2\r\n    return 1.0 * x",
                "new_text": "    # Fixed\r\n    return 1.0 * x + 4.0 * (x ** 2)",
            }
        ],
        path="model.py",
    )
    expected = BASE_MODEL_SOURCE.replace(
        "    # BUG: linear_partial omits shifted quadratic term x^2\n    return 1.0 * x",
        "    # Fixed\n    return 1.0 * x + 4.0 * (x ** 2)",
    )
    assert patched == expected
    assert "\r" not in patched

    # 2. Missing old_text raises clear ProtocolError with search_replace_not_found
    with pytest.raises(ProtocolError) as missing_err:
        apply_search_replace(
            BASE_MODEL_SOURCE,
            [{"old_text": "def nonexistent_helper():\n    pass", "new_text": "pass"}],
            path="model.py",
        )
    assert "not found" in str(missing_err.value)
    assert getattr(missing_err.value, "details", None) == [
        {"path": "action.code_edits", "rule": "search_replace_not_found"}
    ]

    # 3. Ambiguous old_text raises clear ProtocolError with search_replace_ambiguous
    with pytest.raises(ProtocolError) as ambig_err:
        apply_search_replace(
            "a = 1\nb = 1\nc = 1\n",
            [{"old_text": "= 1", "new_text": "= 2"}],
            path="model.py",
        )
    assert "ambiguous" in str(ambig_err.value)
    assert "3 locations" in str(ambig_err.value)
    assert getattr(ambig_err.value, "details", None) == [
        {"path": "action.code_edits", "rule": "search_replace_ambiguous"}
    ]

    # 4. Missing parent for search_replace raises search_replace_missing_parent
    with pytest.raises(ProtocolError) as no_parent_err:
        resolve_code_edit_replacement(
            {"path": "new_file.py", "edits": [{"old_text": "x", "new_text": "y"}]},
            parent_content=None,
        )
    assert getattr(no_parent_err.value, "details", None) == [
        {"path": "action.code_edits", "rule": "search_replace_missing_parent"}
    ]

    # 5. RevisionStore.create produces IDENTICAL revision_id for search_replace vs whole-file replacement
    project = tmp_path / "project"
    _build_v3_vector_project(project, budget=2)
    initialize(project)
    orig_sha = file_hash(project / "model.py")

    store_sr = RevisionStore(tmp_path / "rev_sr")
    store_wf = RevisionStore(tmp_path / "rev_wf")
    sr_edit = CodeEdit.from_search_replace(
        "model.py",
        [
            {
                "old_text": "    # BUG: linear_partial omits shifted quadratic term x^2\r\n    return 1.0 * x",
                "new_text": "    # Fixed\r\n    return 1.0 * x + 4.0 * (x ** 2)",
            }
        ],
        original_sha256=orig_sha,
    )
    wf_edit = CodeEdit("model.py", expected, original_sha256=orig_sha)

    m_sr = store_sr.create(project, "H-test", "D-test", [sr_edit], actor="tester", require_substantive_change=True)
    m_wf = store_wf.create(project, "H-test", "D-test", [wf_edit], actor="tester", require_substantive_change=True)
    assert m_sr["revision_id"] == m_wf["revision_id"]
    assert m_sr["files"] == m_wf["files"]
    assert m_sr["diff"] == m_wf["diff"]
    assert store_sr.verify(m_sr["revision_id"])["revision_id"] == m_sr["revision_id"]

    # 6. original_sha256 mismatch is still enforced for search_replace
    bad_sha_edit = CodeEdit.from_search_replace(
        "model.py",
        [{"old_text": "return 1.0 * x", "new_text": "return 2.0 * x"}],
        original_sha256="0" * 64,
    )
    with pytest.raises(ProtocolError, match="SHA-256"):
        store_sr.create(project, "H-test", "D-test", [bad_sha_edit], actor="tester")

    # 7. Syntax error produced by search_replace is rejected
    bad_syntax_edit = CodeEdit.from_search_replace(
        "model.py",
        [{"old_text": "return 1.0 * x", "new_text": "return (1.0 * x"}],
        original_sha256=orig_sha,
    )
    with pytest.raises(ProtocolError, match="语法错误"):
        store_sr.create(project, "H-test", "D-test", [bad_syntax_edit], actor="tester")


def test_project_adapter_validate_evolution_proposal_search_replace(tmp_path):
    from popper.research.runtime_protocol import parse_action

    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    info = _build_v3_vector_project(project, budget=2)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=6)
    controller = ResearchController(run_dir)
    try:
        adapter = project_adapter_for(controller)
        orig_sha = file_hash(project / "model.py")
        parent_files = {"model.py": {"sha256": orig_sha, "content": BASE_MODEL_SOURCE}}
        parent_cfg = {"mode": "linear_partial"}

        # Valid search_replace passes validate_evolution_proposal
        valid_proposal = parse_action(
            {
                "kind": "evolve_hypothesis",
                "parent_hypothesis_id": info["hid_v1"],
                "mechanism": "Add quadratic term",
                "applicability": "dev:slice:s9",
                "predictions": ["MAE drops"],
                "code_edits": [
                    {
                        "path": "model.py",
                        "edits": [
                            {
                                "old_text": "    return 1.0 * x",
                                "new_text": "    return 1.0 * x + 4.0 * (x ** 2)",
                            }
                        ],
                        "original_sha256": orig_sha,
                    }
                ],
                "rationale": "Fix missing quadratic term",
                "evidence_refs": ["OBS-1"],
                "diagnostic_refs": ["DIAG-1"],
            },
            allow_evolve=True,
        )
        validated = adapter.validate_evolution_proposal(
            valid_proposal, parent_files=parent_files, parent_config=parent_cfg
        )
        assert validated["merged_config"] == parent_cfg
        assert validated["added_files"] == 0
        assert validated["total_patch_bytes"] > 0

        # Missing old_text returns search_replace_not_found
        missing_proposal = parse_action(
            {
                "kind": "evolve_hypothesis",
                "parent_hypothesis_id": info["hid_v1"],
                "mechanism": "Bad hunk",
                "applicability": "dev:slice:s9",
                "predictions": ["MAE drops"],
                "code_edits": [
                    {
                        "path": "model.py",
                        "edits": [{"old_text": "not_in_file()", "new_text": "pass"}],
                    }
                ],
                "rationale": "Missing target",
                "evidence_refs": ["OBS-1"],
            },
            allow_evolve=True,
        )
        with pytest.raises(ProtocolError) as err:
            adapter.validate_evolution_proposal(
                missing_proposal, parent_files=parent_files, parent_config=parent_cfg
            )
        assert getattr(err.value, "details", None) == [
            {"path": "action.code_edits", "rule": "search_replace_not_found"}
        ]
    finally:
        controller.close()


def test_normalize_tool_payload_fills_wrapped_kind_and_unwraps_json_list_refs():
    from popper.research.runtime_protocol import (
        format_repair_feedback,
        normalize_tool_payload,
        parse_action,
    )

    # 1. Wrapped {"action": {...}} omitting "kind" fills action.kind from tool_name
    wrapped_no_kind = {
        "action": {
            "candidate_id": "H-1",
            "rationale": "Run candidate",
            "evidence_refs": '["OBS-1", "OBS-2"]',
        },
        "assessment": None,
    }
    normalized = normalize_tool_payload("execute_candidate", wrapped_no_kind)
    assert normalized["action"]["kind"] == "execute_candidate"
    assert normalized["action"]["evidence_refs"] == ["OBS-1", "OBS-2"]
    parsed = parse_action(normalized["action"], allow_evolve=True)
    assert parsed.kind == "execute_candidate"
    assert parsed.evidence_refs == ["OBS-1", "OBS-2"]

    # 2. Wrapped evolve_hypothesis unwraps both evidence_refs and diagnostic_refs
    wrapped_evo = {
        "action": {
            "parent_hypothesis_id": "H-1",
            "mechanism": "Add interaction",
            "applicability": "dev:slice:s9",
            "predictions": ["MAE decreases"],
            "code_edits": [{"path": "model.py", "edits": [{"old_text": "x", "new_text": "y"}]}],
            "rationale": "Targeted fix",
            "evidence_refs": '["OBS-1"]',
            "diagnostic_refs": '["DIAG-1"]',
        }
    }
    norm_evo = normalize_tool_payload(
        "evolve_hypothesis",
        wrapped_evo,
        allowed_tools={"execute_candidate", "evolve_hypothesis", "stop_planning"},
    )
    assert norm_evo["action"]["kind"] == "evolve_hypothesis"
    assert norm_evo["action"]["evidence_refs"] == ["OBS-1"]
    assert norm_evo["action"]["diagnostic_refs"] == ["DIAG-1"]

    # 3. Invalid non-JSON string for evidence_refs is NOT silently coerced and still fails list_type
    bad_wrapped = {
        "action": {
            "candidate_id": "H-1",
            "rationale": "Run candidate",
            "evidence_refs": "OBS-1",
        }
    }
    norm_bad = normalize_tool_payload("execute_candidate", bad_wrapped)
    assert norm_bad["action"]["evidence_refs"] == "OBS-1"
    with pytest.raises(ProtocolError) as list_err:
        parse_action(norm_bad["action"], allow_evolve=True)
    fb = format_repair_feedback(list_err.value, action_kind="execute_candidate")
    assert any("JSON arrays" in hint for hint in fb.get("repair_hints", []))

    # 4. format_repair_feedback includes concise repair_hints for live PydanticPlannerClient errors
    for rule, expected_substr in (
        ("duplicate_code_path", "one entry per file path"),
        ("original_sha256_mismatch", "sha256"),
        ("search_replace_not_found", "verbatim"),
        ("disallowed_config_key", "allowed_config_keys"),
        ("unknown_evidence", "available_evidence_refs"),
        ("prediction_metric_mismatch", "frozen evaluator metric"),
    ):
        err = ProtocolError("contract rejected")
        err.details = [{"path": "action.code_edits", "rule": rule}]
        fb_rule = format_repair_feedback(err, action_kind="evolve_hypothesis")
        assert fb_rule.get("repair_hints"), f"Missing repair_hints for {rule}"
        assert any(expected_substr in h for h in fb_rule["repair_hints"]), f"{rule}: {fb_rule['repair_hints']}"


def test_validate_prediction_text_allows_f1_feature_names_and_rejects_f1_metric():
    from popper.research.prediction import validate_prediction_text

    # Lowercase feature names like f0/f1, f0 * f1, f1_feature must NOT be rejected on mae-v1
    for ok_text in (
        "MAE drops substantially due to f0/f1 signal.",
        "Adding f0 * f1 interaction reduces error on transport slice.",
        "Dropping noisy f1_feature improves MAE.",
        "Using f0, f1, and f2 features reduces MAE.",
    ):
        validate_prediction_text(ok_text, "mae-v1")

    # Actual F1-score metric mentions must STILL be rejected on mae-v1
    for bad_text in (
        "F1 improves by at least 0.05.",
        "F1-score increases on dev slice.",
        "macro-F1 improves significantly.",
        "micro_f1 rises above 0.8.",
        "f1_score improves by 10%.",
        "f1 score increases.",
        "宏平均提升 0.1。",
    ):
        with pytest.raises(ProtocolError, match="F1"):
            validate_prediction_text(bad_text, "mae-v1")

    # On macro-f1 / binary-f1 evaluators, F1 mentions remain allowed
    validate_prediction_text("macro-F1 improves by 0.05.", "multiclass-macro-f1-v1")
    validate_prediction_text("F1-score improves by 0.05.", "binary-f1-v1")



