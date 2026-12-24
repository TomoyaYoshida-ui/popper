"""Black-box and adversarial tests for dev_diag/dev_select split & isolation (M4-1-G2, G4, G5)."""
from __future__ import annotations

import copy
import json
import math
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from popper.capabilities import extra_available
from popper.core import ProtocolError, digest, file_hash, initialize, read_json, write_json
from popper.research.controller import ResearchController
from popper.research.diagnostics import (
    DEV_SPLIT_SCHEMA,
    extract_dev_split_policy,
    load_diagnostics,
    partition_dev_rows,
    validate_dev_split_policy,
)
from popper.research.evaluation_service import IndependentEvaluator, evaluate_dev_folds_request
from popper.research.project_adapter import RegisteredProjectAdapter
from popper.research.proof_bundle import compile_proof_bundle, verify_proof_bundle
from popper.research.runtime import ResearchRuntime
from popper.research.store import ResearchStore
from popper.research.unit_comparison import SCHEMA as UNIT_V2_SCHEMA


VALID_POLICY = {"schema": DEV_SPLIT_SCHEMA, "diag_ratio": 0.5, "seed": 20261009}


# ---------------------------------------------------------------------------
# WS-1: Policy validation, partition_dev_rows, and score_dev_folds subprocess
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_policy",
    [
        "not-a-dict",
        {"schema": DEV_SPLIT_SCHEMA, "diag_ratio": 0.5},  # missing seed
        {"schema": DEV_SPLIT_SCHEMA, "diag_ratio": 0.5, "seed": 1, "project_diag_only_in_context": False},  # opt-out forbidden
        {"schema": DEV_SPLIT_SCHEMA, "diag_ratio": 0.5, "seed": 1, "extra": True},
        {"schema": "dev-diag-select/v0", "diag_ratio": 0.5, "seed": 1},
        {"schema": DEV_SPLIT_SCHEMA, "diag_ratio": 0.19, "seed": 1},
        {"schema": DEV_SPLIT_SCHEMA, "diag_ratio": 0.81, "seed": 1},
        {"schema": DEV_SPLIT_SCHEMA, "diag_ratio": float("nan"), "seed": 1},
        {"schema": DEV_SPLIT_SCHEMA, "diag_ratio": 0.5, "seed": True},  # bool is not int
        {"schema": DEV_SPLIT_SCHEMA, "diag_ratio": 0.5, "seed": "1"},
    ],
)
def test_validate_dev_split_policy_rejects_malformed_and_opt_out_flags(bad_policy):
    with pytest.raises(ProtocolError):
        validate_dev_split_policy(bad_policy, planning_protocol="research-runtime/v1", evaluator_id="mae-v1")


def test_validate_dev_split_policy_rejects_non_v1_staged_treatment_and_mismatch():
    # Permits research-runtime/v1 and research-runtime/v3; rejects legacy, v2, and unknown protocols
    normalized_v3 = validate_dev_split_policy(
        VALID_POLICY, planning_protocol="research-runtime/v3", evaluator_id="mae-v1"
    )
    assert normalized_v3 == VALID_POLICY
    for proto in ("legacy", "research-runtime/v2", "research-runtime/v99"):
        with pytest.raises(ProtocolError, match="research-runtime/v1"):
            validate_dev_split_policy(VALID_POLICY, planning_protocol=proto, evaluator_id="mae-v1")

    # Rejects STAGED_ARTIFACTS and TreatmentEffectV1 (units_from_data=True)
    with pytest.raises(ProtocolError, match="aligned_prediction"):
        validate_dev_split_policy(
            VALID_POLICY, planning_protocol="research-runtime/v1", evaluator_id="algorithm-throughput-v1"
        )
    with pytest.raises(ProtocolError, match="aligned_prediction"):
        validate_dev_split_policy(
            VALID_POLICY, planning_protocol="research-runtime/v1", evaluator_id="treatment-effect-v1"
        )
    with pytest.raises(ProtocolError, match="units_from_data"):
        validate_dev_split_policy(
            VALID_POLICY, planning_protocol="research-runtime/v1", evaluator_id="mae-v1", units_from_data=True
        )

    # Rejects conflicting policies between experiment.json and judgment-protocol.json
    spec = {
        "metadata": {"planning_protocol": "research-runtime/v1"},
        "metric": {"name": "mae", "direction": "min"},
        "evaluator_id": "mae-v1",
        "dev_split_policy": VALID_POLICY,
    }
    protocol = {"dev_split_policy": {**VALID_POLICY, "seed": 999}}
    with pytest.raises(ProtocolError, match="conflicting"):
        extract_dev_split_policy(spec, protocol)


def test_partition_dev_rows_unit_grouping_slice_filtering_and_label_feasibility():
    # 1. Deterministic unit grouping: ID-first + integral-x fallback + fail-closed missing key
    rows = [
        {"id": "a0", "x": 100.0, "y": 1.0},
        {"id": "a1", "x": 100.0, "y": 2.0},  # shares group via id/x
        {"id": "b0", "x": 200.0, "y": 3.0},
        {"id": "b1", "x": 200.0, "y": 4.0},
        {"id": "c0", "x": 300.0, "y": 5.0},
        {"id": "d0", "x": 400.0, "y": 6.0},
    ]
    groups = {"a0": "gA", "a1": "gA", "200": "gB", "300": "gC", "400": "gD"}
    part1 = partition_dev_rows(rows, "mae-v1", VALID_POLICY, groups=groups)
    part2 = partition_dev_rows(rows, "mae-v1", VALID_POLICY, groups=groups)
    assert part1 == part2
    assert set(part1["dev_diag_ids"]) & set(part1["dev_select_ids"]) == set()
    assert set(part1["dev_diag_ids"]) | set(part1["dev_select_ids"]) == {r["id"] for r in rows}
    assert set(part1["dev_diag_units"]) & set(part1["dev_select_units"]) == set()
    # Rows sharing group gA or gB stay together in the same fold
    assert ("a0" in part1["dev_diag_ids"]) == ("a1" in part1["dev_diag_ids"])
    assert ("b0" in part1["dev_diag_ids"]) == ("b1" in part1["dev_diag_ids"])

    # Missing group key fails closed
    bad_groups = {k: v for k, v in groups.items() if k != "400"}
    with pytest.raises(ProtocolError, match="no registered entry in groups"):
        partition_dev_rows(rows, "mae-v1", VALID_POLICY, groups=bad_groups)

    # 2. analysis_slice_splits filtering: test-only slices are ignored during dev partitioning
    test_only_slices = [{"slice_id": "s1", "rule": {"kind": "id_prefix", "value": "only_one_unit_"}}]
    part_ignored = partition_dev_rows(
        rows,
        "mae-v1",
        VALID_POLICY,
        groups=groups,
        analysis_slices=test_only_slices,
        analysis_slice_splits=["test"],
    )
    assert part_ignored["n_dev_diag"] + part_ignored["n_dev_select"] == len(rows)

    # Missing slice row in one fold when slice IS registered for "dev" fails closed
    singleton_dev_slice = [{"slice_id": "s1", "rule": {"kind": "id_prefix", "value": "c0"}}]
    with pytest.raises(ProtocolError, match="0 rows"):
        partition_dev_rows(
            rows,
            "mae-v1",
            VALID_POLICY,
            groups=groups,
            analysis_slices=singleton_dev_slice,
            analysis_slice_splits=["dev"],
        )

    # 3. Label stratification & per-fold feasibility for binary-f1-v1, mlebench-pizza-auc-v1, multiclass-macro-f1-v1
    bf1_rows = [{"id": f"bf-{i}", "features": [float(i)], "label": 1 if i < 4 else 0} for i in range(10)]
    bf1_part = partition_dev_rows(bf1_rows, "binary-f1-v1", VALID_POLICY)
    bf1_map = {r["id"]: r["label"] for r in bf1_rows}
    assert any(bf1_map[rid] == 1 for rid in bf1_part["dev_diag_ids"])
    assert any(bf1_map[rid] == 1 for rid in bf1_part["dev_select_ids"])

    # Only 1 positive row across all dev rows -> impossible for both folds to have >=1 positive
    bf1_bad = [{"id": f"bf-{i}", "features": [float(i)], "label": 1 if i == 0 else 0} for i in range(6)]
    with pytest.raises(ProtocolError, match="binary-f1-v1"):
        partition_dev_rows(bf1_bad, "binary-f1-v1", VALID_POLICY)

    # mlebench-pizza-auc-v1 needs both {0, 1} in both folds
    pizza_rows = [{"id": f"pz-{i}", "text": f"req {i}", "label": i % 2} for i in range(8)]
    pz_part = partition_dev_rows(pizza_rows, "mlebench-pizza-auc-v1", VALID_POLICY)
    pz_map = {r["id"]: r["label"] for r in pizza_rows}
    assert {pz_map[rid] for rid in pz_part["dev_diag_ids"]} == {0, 1}
    assert {pz_map[rid] for rid in pz_part["dev_select_ids"]} == {0, 1}

    pizza_bad = [{"id": f"pz-{i}", "text": f"req {i}", "label": 0 if i < 5 else 1} for i in range(6)]
    with pytest.raises(ProtocolError, match="mlebench-pizza-auc-v1"):
        partition_dev_rows(pizza_bad, "mlebench-pizza-auc-v1", VALID_POLICY)

    # multiclass-macro-f1-v1 needs all classes in both folds
    mc_rows = [{"id": f"mc-{i}", "features": [float(i)], "label": i % 3} for i in range(9)]
    mc_part = partition_dev_rows(mc_rows, "multiclass-macro-f1-v1", VALID_POLICY)
    mc_map = {r["id"]: r["label"] for r in mc_rows}
    assert {mc_map[rid] for rid in mc_part["dev_diag_ids"]} == {0, 1, 2}
    assert {mc_map[rid] for rid in mc_part["dev_select_ids"]} == {0, 1, 2}

    mc_bad = [{"id": f"mc-{i}", "features": [float(i)], "label": 0 if i < 4 else (1 if i < 7 else 2)} for i in range(8)]
    with pytest.raises(ProtocolError, match="multiclass-macro-f1-v1"):
        partition_dev_rows(mc_bad, "multiclass-macro-f1-v1", VALID_POLICY)


def test_score_dev_folds_subprocess_group_mean_and_tamper_guards(tmp_path):
    project = tmp_path / "project"
    eval_dir = tmp_path / "run_dir" / "evaluations"
    project.mkdir(parents=True)
    eval_dir.mkdir(parents=True)

    # Unbalanced groups across 2 strata (s1: 4-row groups, s2: 1-row groups) so BOTH
    # dev_diag and dev_select are guaranteed to receive one 4-row group (err=0.0) and one 1-row group (err=1.0).
    dev_rows = [
        {"id": "s1-d1-a", "x": 1.0, "y": 1.0},
        {"id": "s1-d1-b", "x": 2.0, "y": 1.0},
        {"id": "s1-d1-c", "x": 3.0, "y": 1.0},
        {"id": "s1-d1-d", "x": 4.0, "y": 1.0},
        {"id": "s2-d2-a", "x": 5.0, "y": 2.0},
        {"id": "s1-s1-a", "x": 6.0, "y": 1.0},
        {"id": "s1-s1-b", "x": 7.0, "y": 1.0},
        {"id": "s1-s1-c", "x": 8.0, "y": 1.0},
        {"id": "s1-s1-d", "x": 9.0, "y": 1.0},
        {"id": "s2-s2-a", "x": 10.0, "y": 2.0},
    ]
    groups = {
        "s1-d1-a": "g_d1", "s1-d1-b": "g_d1", "s1-d1-c": "g_d1", "s1-d1-d": "g_d1",
        "s2-d2-a": "g_d2",
        "s1-s1-a": "g_s1", "s1-s1-b": "g_s1", "s1-s1-c": "g_s1", "s1-s1-d": "g_s1",
        "s2-s2-a": "g_s2",
    }
    dev_path = project / "dev.json"
    test_path = project / "test.json"
    write_json(dev_path, dev_rows)
    write_json(test_path, [{"id": "holdout-1", "x": 0.0, "y": 0.0}])
    spec = {
        "name": "folds-subproc",
        "objective": "Test folds subprocess",
        "metadata": {"planning_protocol": "research-runtime/v1"},
        "entrypoint": "model.py",
        "code_files": ["model.py"],
        "train": "train.json",
        "dev": "dev.json",
        "test": "test.json",
        "baseline": {"k": 0},
        "candidates": [{"k": 1}],
        "metric": {"name": "mae", "direction": "min"},
        "evaluator_id": "mae-v1",
        "seeds": [17],
        "budget": 1,
        "timeout_seconds": 30,
        "min_improvement": 0.05,
        "analysis_slices": [
            {"slice_id": "s1", "rule": {"kind": "id_prefix", "value": "s1-"}},
            {"slice_id": "s2", "rule": {"kind": "id_prefix", "value": "s2-"}},
        ],
        "analysis_slice_splits": ["dev"],
        "dev_split_policy": VALID_POLICY,
    }
    write_json(project / "experiment.json", spec)
    pred_path = eval_dir.parent / "predictions-17.json"
    # Predict 1.0 for every row -> error 0.0 on y=1.0 rows (4 rows per group), error 1.0 on y=2.0 rows (1 row per group).
    write_json(pred_path, [{"id": r["id"], "prediction": 1.0} for r in dev_rows])

    from popper.core import EVALUATORS

    state = {
        "spec": spec,
        "evaluator_id": "mae-v1",
        "evaluator_hash": digest(EVALUATORS["mae-v1"]),
        "input_hashes": {"dev.json": file_hash(dev_path)},
    }
    preds = [{"seed": 17, "path": str(pred_path), "sha256": file_hash(pred_path)}]
    evaluator = IndependentEvaluator(project, eval_dir)

    resp = evaluator.score_dev_folds(state, "RUN-folds-1", preds, VALID_POLICY, groups=groups)
    assert resp["schema_version"] == "dev-folds/v1"
    for fold_key in ("dev_diag", "dev_select"):
        fold = resp[fold_key]
        assert fold["n"] == 5
        assert math.isclose(fold["mean"], 0.2, rel_tol=1e-9)
        assert math.isclose(fold["group_mean"], 0.5, rel_tol=1e-9)
        assert math.isclose(fold["slices"][0]["group_mean"], 0.0, rel_tol=1e-9)
        assert math.isclose(fold["slices"][1]["group_mean"], 1.0, rel_tol=1e-9)

    # Cached idempotent replay
    resp_again = evaluator.score_dev_folds(state, "RUN-folds-1", preds, VALID_POLICY, groups=groups)
    assert resp_again == resp

    # Rejects test split
    with pytest.raises(ProtocolError):
        evaluator.score_dev_folds(state, "RUN-folds-test", preds, VALID_POLICY, split="test", groups=groups)

    # Tampering dev_folds.json fails closed
    folds_json = eval_dir / "RUN-folds-1" / "dev_folds.json"
    tampered = read_json(folds_json)
    tampered["dev_select"]["mean"] = 0.0
    write_json(folds_json, tampered)
    with pytest.raises(ProtocolError):
        evaluator.score_dev_folds(state, "RUN-folds-1", preds, VALID_POLICY, groups=groups)

    # Missing dev_folds.request.json fails closed
    (eval_dir / "RUN-folds-1" / "dev_folds.request.json").unlink()
    with pytest.raises(ProtocolError):
        evaluator.score_dev_folds(state, "RUN-folds-1", preds, VALID_POLICY, groups=groups)

    # Direct CLI --folds-request / --folds-response invocation rejects test.json
    bad_req = eval_dir / "bad_req.json"
    bad_resp = eval_dir / "bad_resp.json"
    write_json(
        bad_req,
        {
            "schema_version": "dev-folds/v1",
            "request_id": "RUN-cli-bad",
            "dataset": str(test_path),
            "dataset_sha256": file_hash(test_path),
            "evaluator_id": "mae-v1",
            "evaluator_hash": state["evaluator_hash"],
            "predictions": preds,
            "expected_seeds": [17],
            "scoring_code_sha256": resp["scoring_code_sha256"],
            "dev_diag_ids": ["holdout-1"],
            "dev_select_ids": ["holdout-1"],
            "split_policy": VALID_POLICY,
        },
    )
    req_payload = read_json(bad_req)
    assert isinstance(req_payload, dict)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "popper.research.evaluation_service",
            "--folds-request",
            str(bad_req),
            "--folds-response",
            str(bad_resp),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode != 0
    assert not bad_resp.exists()


# ---------------------------------------------------------------------------
# WS-2 Integration & Adversarial Anti-Overfitting Crossover (M4-1-G4, G5)
# ---------------------------------------------------------------------------


def _build_crossover_project(project: Path, *, policy: dict | None = VALID_POLICY, protocol_policy=None) -> tuple[dict, str, str, str, dict]:
    """Build a paired-unit-ci/v2 + research-runtime/v1 project where:
    - Candidate A (degree=2) overfits dev_diag AND wins full-dev MSE,
    - Candidate B (degree=1) wins dev_select MSE.
    """
    project.mkdir(parents=True, exist_ok=True)
    source = (Path(__file__).resolve().parents[1] / "examples/quadratic/model.py").read_text(encoding="utf-8")
    old = '    Path(args.output).write_text(json.dumps(result, allow_nan=False), encoding="utf-8")'
    audit = '''
    import hashlib
    def sha(value):
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()
    config = load(args.config)
    audit = {"schema": "polynomial/v1", "seed": int(args.seed), "degree": degree,
             "coefficients": weights, "coefficients_sha256": sha(weights), "config_sha256": sha(config)}
    target = Path(args.output).parent / ("model-audit-" + args.seed + ".json")
    target.write_text(json.dumps(audit, allow_nan=False), encoding="utf-8")
'''
    (project / "model.py").write_text(source.replace(old, old + audit), encoding="utf-8")

    # Symmetric training data: y = x + 0.5 * x^2 over distinct symmetric x values (E[x]=0)
    # Using x_k in +/- {1.0 + 0.1*k} -> E[x^2] = mean(x^2); deg0 = 0.5*E[x^2], deg1 = 0.5*E[x^2] + x, deg2 = x + 0.5*x^2
    xs_pos = [1.0 + 0.1 * k for k in range(8)]
    train_xs = [v for x in xs_pos for v in (-x, x)]
    ex2 = sum(x ** 2 for x in train_xs) / len(train_xs)
    c1_intercept = 0.5 * ex2
    train_rows = [
        {"id": f"fitting-train-{k}", "x": x, "y": x + 0.5 * (x ** 2)}
        for k, x in enumerate(train_xs)
    ]
    write_json(project / "train.json", train_rows)

    groups: dict[str, str] = {}
    # 80 dev rows (40 diagnostic-, 40 transport-) with unique x values across all splits
    dev_skeleton = []
    for i in range(80):
        domain = "diagnostic" if i % 2 == 0 else "transport"
        rid = f"{domain}-dev-{i}"
        groups[rid] = rid
        dev_skeleton.append({"id": rid, "x": float(i), "y": 0.0})

    slices = [
        {"slice_id": "s9", "rule": {"kind": "id_prefix", "value": "transport-"}},
        {"slice_id": "s7", "rule": {"kind": "id_prefix", "value": "diagnostic-"}},
    ]
    partition = partition_dev_rows(
        dev_skeleton,
        "mse-v1",
        policy or VALID_POLICY,
        groups=groups,
        analysis_slices=slices,
        analysis_slice_splits=["dev"],
    )
    diag_set = set(partition["dev_diag_ids"])
    dev_rows = []
    for idx, item in enumerate(dev_skeleton):
        jitter = 0.001 * idx
        if item["id"] in diag_set:
            # dev_diag: degree=2 fits closely (near 0), degree=1 is far off
            x = 4.0 + jitter
            y = x + 0.5 * (x ** 2)
        else:
            # dev_select: degree=1 fits closely (err ~ 0.01524), degree=2 is far off
            x = 2.0 + jitter
            y = c1_intercept + x + 0.123456
        dev_rows.append({"id": item["id"], "x": x, "y": y})
    write_json(project / "dev.json", dev_rows)

    test_rows = []
    for i in range(48):
        domain = "diagnostic" if i % 2 == 0 else "transport"
        x = 2.5 + 0.001 * i
        rid = f"{domain}-test-{i}"
        groups[rid] = rid
        test_rows.append({"id": rid, "x": x, "y": c1_intercept + x})
    write_json(project / "test.json", test_rows)
    write_json(project / "oracle-private.json", {"generator": "crossover-oracle-secret"})

    baseline = {"degree": 0}
    cand_a = {"degree": 2}  # overfits dev_diag
    cand_b = {"degree": 1}  # wins dev_select
    candidates = [cand_a, cand_b]

    hid_base = "H-control-" + digest(baseline)[:12]
    hid_a = "H-" + digest({"index": 0, "config": cand_a})[:16]
    hid_b = "H-" + digest({"index": 1, "config": cand_b})[:16]
    alt_a = "H-equivalence-0"
    alt_b = "H-equivalence-1"

    registered = {
        digest(baseline): {"config": baseline, "hypothesis_id": hid_base, "is_baseline": True},
        digest(cand_a): {"config": cand_a, "hypothesis_id": hid_a, "is_baseline": False},
        digest(cand_b): {"config": cand_b, "hypothesis_id": hid_b, "is_baseline": False},
    }
    predictions = {
        hid_a: {"operator": "gt", "threshold": 0.05},
        alt_a: {"operator": "between", "threshold": [-0.05, 0.05]},
        hid_b: {"operator": "gt", "threshold": 0.05},
        alt_b: {"operator": "between", "threshold": [-0.05, 0.05]},
    }
    contrasts = {hid_a: {"alternative_id": alt_a}, hid_b: {"alternative_id": alt_b}}

    protocol = {
        "schema": UNIT_V2_SCHEMA,
        "metric": {"name": "mse", "direction": "min"},
        "effect": "relative_mse_improvement",
        "aggregation": "equal_analysis_unit_mean_mse",
        "unit": "ratio",
        "confidence": 0.95,
        "bootstrap_samples": 10000,
        "bootstrap_seed": 101,
        "minimum_units": 30,
        "model_seed": 23,
        "groups": groups,
        "configurations": registered,
        "hypothesis_predictions": predictions,
        "hypothesis_contrasts": contrasts,
        "primary_dev_prefix": "transport-",
        "analysis_scopes": {"dev:slice:s7": "diagnostic-", "dev:slice:s9": "transport-"},
        "artifact_validator": "polynomial/v1",
        "selection_metric": "candidate_mse",
        "analysis_unit": {
            "kind": "observation",
            "definition": "One independently generated observation per frozen unit",
            "training_seeds_are_analysis_units": False,
        },
        "confirmation_policy": {
            "schema": "selected_by_registered_dev_metric/v1",
            "selection_metric": "candidate_mse",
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
    if protocol_policy is not None:
        protocol["dev_split_policy"] = protocol_policy

    spec = {
        "name": "crossover-anti-overfit",
        "objective": "Verify dev_diag/dev_select isolation and anti-overfitting selection.",
        "metadata": {"planning_protocol": "research-runtime/v1"},
        "entrypoint": "model.py",
        "code_files": ["model.py"],
        "train": "train.json",
        "dev": "dev.json",
        "test": "test.json",
        "baseline": baseline,
        "candidates": candidates,
        "metric": protocol["metric"],
        "seeds": [23],
        "budget": 2,
        "timeout_seconds": 30,
        "min_improvement": 0.05,
        "provenance_files": ["judgment-protocol.json"],
        "analysis_slices": slices,
        "analysis_slice_splits": ["dev"],
    }
    if policy is not None:
        spec["dev_split_policy"] = policy
    write_json(project / "experiment.json", spec)
    write_json(project / "judgment-protocol.json", protocol)
    return partition, hid_base, hid_a, hid_b, protocol


def test_ws2_adapter_and_controller_reject_invalid_dev_split_policies(tmp_path):
    # Non-v1 protocol declaring dev_split_policy fails closed in preflight/initialize
    p1 = tmp_path / "non_v1"
    _build_crossover_project(p1)
    spec = read_json(p1 / "experiment.json")
    del spec["metadata"]
    write_json(p1 / "experiment.json", spec)
    initialize(p1)
    with pytest.raises(ProtocolError):
        ResearchController.initialize(p1, tmp_path / "run_non_v1")

    # Conflicting policy between experiment.json and judgment-protocol.json fails closed
    p2 = tmp_path / "conflict"
    _build_crossover_project(p2, policy=VALID_POLICY, protocol_policy={**VALID_POLICY, "seed": 77})
    initialize(p2)
    with pytest.raises(ProtocolError):
        ResearchController.initialize(p2, tmp_path / "run_conflict")

    # STAGED_ARTIFACTS declaring dev_split_policy fails closed
    p3 = tmp_path / "staged"
    shutil.copytree(
        Path(__file__).resolve().parents[1] / "examples/throughput-sort",
        p3,
        ignore=shutil.ignore_patterns(".popper", "__pycache__"),
    )
    staged_spec = read_json(p3 / "experiment.json")
    staged_spec["metadata"] = {"planning_protocol": "research-runtime/v1"}
    staged_spec["dev_split_policy"] = VALID_POLICY
    write_json(p3 / "experiment.json", staged_spec)
    initialize(p3)
    with pytest.raises(ProtocolError):
        ResearchController.initialize(p3, tmp_path / "run_staged")


@pytest.mark.skipif(not extra_available("analysis"), reason="analysis extra required for paired-unit-ci/v2")
def test_end_to_end_adversarial_crossover_isolation_selection_and_proof_bundle(tmp_path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    partition, hid_base, hid_a, hid_b, _protocol = _build_crossover_project(project)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=8)

    controller = ResearchController(run_dir)
    try:
        # Execute both candidates through ResearchRuntime (evidence_driven profile)
        runtime = controller.planning_runtime(session_id="cross-ed", profile="evidence_driven", max_experiments=2)

        # Before execution, preview_context is read-only and has empty diagnostics
        cursor_before = controller.store.event_cursor()
        preview0 = ResearchRuntime.preview_context(controller, profile="evidence_driven")
        assert controller.store.event_cursor() == cursor_before
        assert preview0["diagnostics"]["entries"] == []

        runtime.apply_proposal(
            {"action": {"kind": "execute_candidate", "candidate_id": hid_a, "rationale": "Run A", "evidence_refs": []},
             "assessment": None},
            step=0,
            trusted_local=True,
        )
        runtime.apply_proposal(
            {"action": {"kind": "execute_candidate", "candidate_id": hid_b, "rationale": "Run B", "evidence_refs": []},
             "assessment": None},
            step=1,
            trusted_local=True,
        )

        # Verify H-control-* skipped DIAG-* emission while producing baseline dev_folds.json
        diags = load_diagnostics(run_dir)
        assert len(diags) == 2
        assert {d["hypothesis_id"] for d in diags} == {hid_a, hid_b}
        assert hid_base not in {d["hypothesis_id"] for d in diags}
        for d in diags:
            assert d["source_split"] == "dev_diag"
            assert d["n_rows"] == partition["n_dev_diag"]

        # Baseline run still produced dev_folds.json
        base_obs = next(o for o in controller.store.list("observation") if o["hypothesis_id"] == hid_base)
        base_folds_path = Path(base_obs["artifact_id"]).parent / "dev_folds.json"
        assert base_folds_path.is_file()
        base_folds = read_json(base_folds_path)

        # Verify crossover math: A beats B on dev_diag AND full dev, but B beats A on dev_select!
        cand_a_obs = next(
            o for o in controller.store.list("observation")
            if o["hypothesis_id"] == hid_a and o["scope"] == "dev:slice:s9"
        )
        cand_b_obs = next(
            o for o in controller.store.list("observation")
            if o["hypothesis_id"] == hid_b and o["scope"] == "dev:slice:s9"
        )
        assert cand_a_obs["value"] < cand_b_obs["value"]  # Full dev favors A!
        folds_a = read_json(Path(cand_a_obs["artifact_id"]).parent / "dev_folds.json")
        folds_b = read_json(Path(cand_b_obs["artifact_id"]).parent / "dev_folds.json")
        diag_s9_a = next(s["mean"] for s in folds_a["dev_diag"]["slices"] if s["slice_id"] == "s9")
        diag_s9_b = next(s["mean"] for s in folds_b["dev_diag"]["slices"] if s["slice_id"] == "s9")
        sel_s9_a = next(s["mean"] for s in folds_a["dev_select"]["slices"] if s["slice_id"] == "s9")
        sel_s9_b = next(s["mean"] for s in folds_b["dev_select"]["slices"] if s["slice_id"] == "s9")
        assert diag_s9_a < diag_s9_b  # A wins dev_diag
        assert sel_s9_b < sel_s9_a    # B wins dev_select

        # Verify ResearchRuntime.context() isolation across both generic_iteration and evidence_driven
        cursor_mid = controller.store.event_cursor()
        ctx_ed = ResearchRuntime.preview_context(controller, profile="evidence_driven")
        ctx_gi = ResearchRuntime.preview_context(controller, profile="generic_iteration")
        assert controller.store.event_cursor() == cursor_mid

        assert ctx_gi == {k: v for k, v in ctx_ed.items() if k != "structured_judgments"}
        assert len(ctx_ed["diagnostics"]["entries"]) == 2
        assert all(e["source_split"] == "dev_diag" for e in ctx_ed["diagnostics"]["entries"])

        # raw_evidence contains ONLY dev_diag metrics and withholds full-dev / dev_select fields
        assert ctx_ed["raw_evidence"]
        for item in ctx_ed["raw_evidence"]:
            assert item["fold"] == "dev_diag"
            for forbidden_field in (
                "mean_effect", "ci95", "baseline_mae", "candidate_mae",
                "baseline_mse", "candidate_mse", "n_units", "quality", "value",
            ):
                assert forbidden_field not in item
            assert "candidate_diag_value" in item

        # Verify specific dev_diag values match dev_folds["dev_diag"] and NOT dev_select or full dev
        assert sel_s9_b > 0.01
        isolated_sections = json.dumps({
            "diagnostics": ctx_ed["diagnostics"],
            "raw_evidence": ctx_ed["raw_evidence"],
            "structured_judgments": ctx_ed["structured_judgments"],
            "memory": ctx_ed["memory"],
        })
        assert str(sel_s9_b) not in isolated_sections
        assert str(sel_s9_a) not in isolated_sections
        assert str(round(sel_s9_b, 6)) not in isolated_sections
        assert str(round(cand_b_obs["value"], 6)) not in isolated_sections
        assert "dev_select" not in json.dumps(ctx_ed["diagnostics"])
        assert "dev_select" not in json.dumps(ctx_ed["raw_evidence"])
        assert "dev_select" not in json.dumps(ctx_ed["memory"])

        # structured_judgments withholds full-dev judgment outcomes
        assert ctx_ed["structured_judgments"]
        for sj in ctx_ed["structured_judgments"]:
            assert sj["fold"] == "dev_diag"
            assert sj["judgment_withheld"] == "dev_select_isolation"
            for withheld_key in ("old_judgment", "new_judgment", "reason", "next_action"):
                assert withheld_key not in sj

        # memory records observations (`observed <OBS-*>`) without full-dev judgment outcomes
        assert ctx_ed["memory"]["entries"]
        mem_blob = json.dumps(ctx_ed["memory"])
        for verdict_word in ("supported", "refuted", "inconclusive"):
            assert verdict_word not in mem_blob
        assert all(": observed OBS-" in mem["text"] for mem in ctx_ed["memory"]["entries"])

        # DIAG-* cannot be used in revise_hypothesis evidence_refs
        diag_id = ctx_ed["diagnostics"]["entries"][0]["diag_id"]
        with pytest.raises(ProtocolError) as ref_err:
            runtime._validate_refs([diag_id], ctx_ed)
        assert ref_err.value.details == [{"path": "action.evidence_refs", "rule": "unknown_evidence"}]

        # select_finalist() selects Candidate B via dev_select!
        selected = RegisteredProjectAdapter(controller).select_finalist()
        assert selected is not None
        assert selected["hypothesis_id"] == hid_b
        assert selected["selection_receipt"]["selection_split"] == "dev_select"
        assert math.isclose(selected["dev_value"], sel_s9_b, rel_tol=1e-9)

        # run_dir-less SimpleNamespace caller (like study_jobs.preview_study_action) also selects Candidate B!
        reader = SimpleNamespace(
            project=project,
            manifest=controller.manifest,
            store=controller.store,
            _verify_inputs=controller._verify_inputs,
        )
        selected_ns = RegisteredProjectAdapter(reader).select_finalist()
        assert selected_ns is not None
        assert selected_ns["hypothesis_id"] == hid_b
        assert selected_ns["selection_receipt"] == selected["selection_receipt"]

        # Tampering / removing dev_folds.json fails closed in both context() and select_finalist()
        folds_b_path = Path(cand_b_obs["artifact_id"]).parent / "dev_folds.json"
        saved_folds_b = folds_b_path.read_text(encoding="utf-8")
        try:
            write_json(folds_b_path, {**folds_b, "dev_select": {**folds_b["dev_select"], "mean": 999.0}})
            with pytest.raises(ProtocolError):
                ResearchRuntime.preview_context(controller, profile="evidence_driven")
            with pytest.raises(ProtocolError):
                RegisteredProjectAdapter(controller).select_finalist()

            folds_b_path.unlink()
            with pytest.raises(ProtocolError):
                ResearchRuntime.preview_context(controller, profile="evidence_driven")
            with pytest.raises(ProtocolError):
                RegisteredProjectAdapter(controller).select_finalist()
        finally:
            folds_b_path.write_text(saved_folds_b, encoding="utf-8")

        # Stop planning, confirm Candidate B, and verify ResearchStore & Proof Bundle v1
        runtime.apply_proposal(
            {"action": {"kind": "stop_planning", "rationale": "Select best dev_select", "evidence_refs": []},
             "assessment": None},
            step=2,
            trusted_local=True,
        )
        finalist_receipt = runtime.result()["finalist"]["selection_receipt"]
        controller.prepare_registered_selection(selection_receipt=finalist_receipt)
        confirmed = controller.confirm(trusted_local=True)
        assert confirmed["phase"] == "concluded"
        assert confirmed["claims"][0]["hypothesis_id"] == hid_b
        assert controller.store.verify()["ok"] is True
    finally:
        controller.close()

    # Proof Bundle v1 (zip & dir) verify offline with holdout_labels_excluded=True and zero leakage
    for fmt in ("zip", "dir"):
        out_bundle = tmp_path / (f"bundle.{fmt}" if fmt == "zip" else "bundle_dir")
        compile_proof_bundle(run_dir, out_bundle, format=fmt)
        isolated = tmp_path / f"isolated_{fmt}"
        isolated.mkdir()
        iso_target = isolated / out_bundle.name
        if fmt == "zip":
            shutil.copy2(out_bundle, iso_target)
        else:
            shutil.copytree(out_bundle, iso_target)
        verified = verify_proof_bundle(iso_target)
        assert verified["ok"] is True, verified.get("reason")
        assert verified["holdout_labels_excluded"] is True
        if fmt == "zip":
            with zipfile.ZipFile(iso_target, "r") as zf:
                names = set(zf.namelist())
                assert "project/test.json" not in names
                assert "project/oracle-private.json" not in names


def test_ws2_select_finalist_grouped_metric_alignment(tmp_path):
    """Verify select_finalist uses dev_select.group_mean for paired-unit-ci/v1 & figs-grouped-ci/v1."""
    for schema in ("paired-unit-ci/v1", "figs-grouped-ci/v1"):
        sub = tmp_path / schema.replace("/", "_")
        project = sub / "project"
        eval_dir = sub / "run_dir" / "evaluations"
        project.mkdir(parents=True)
        eval_dir.mkdir(parents=True)

        dev_rows = [
            {"id": "big-d1-0", "x": 0, "y": 1.0},
            {"id": "big-d1-1", "x": 1, "y": 1.0},
            {"id": "big-d1-2", "x": 2, "y": 1.0},
            {"id": "sml-d2-0", "x": 3, "y": 2.0},
            {"id": "big-s1-0", "x": 4, "y": 1.0},
            {"id": "big-s1-1", "x": 5, "y": 1.0},
            {"id": "big-s1-2", "x": 6, "y": 1.0},
            {"id": "sml-s2-0", "x": 7, "y": 2.0},
        ]
        groups = {
            "big-d1-0": "gA", "big-d1-1": "gA", "big-d1-2": "gA", "sml-d2-0": "gB",
            "big-s1-0": "gC", "big-s1-1": "gC", "big-s1-2": "gC", "sml-s2-0": "gD",
        }
        dev_path = project / "dev.json"
        write_json(dev_path, dev_rows)
        write_json(project / "test.json", [{"id": "t0", "x": 8, "y": 1.0}])

        spec = {
            "name": "grouped-select",
            "objective": "Grouped dev_select check",
            "metadata": {"planning_protocol": "research-runtime/v1"},
            "entrypoint": "model.py",
            "code_files": ["model.py"],
            "train": "train.json",
            "dev": "dev.json",
            "test": "test.json",
            "baseline": {"k": 0},
            "candidates": [{"k": 1}, {"k": 2}],
            "metric": {"name": "mae", "direction": "min"},
            "evaluator_id": "mae-v1",
            "seeds": [17],
            "budget": 2,
            "timeout_seconds": 30,
            "min_improvement": 0.05,
            "provenance_files": ["judgment-protocol.json"],
            "analysis_slices": [
                {"slice_id": "s1", "rule": {"kind": "id_prefix", "value": "big-"}},
                {"slice_id": "s2", "rule": {"kind": "id_prefix", "value": "sml-"}},
            ],
            "analysis_slice_splits": ["dev"],
            "dev_split_policy": VALID_POLICY,
        }
        protocol = {
            "schema": schema,
            "metric": {"name": "mae", "direction": "min"},
            "model_seed": 17,
            "groups": groups,
            "primary_dev_prefix": "",
            "analysis_scopes": {"dev:slice:s1": "big-", "dev:slice:s2": "sml-"},
            "hypothesis_predictions": {"H-a": {"operator": "gt", "threshold": 0.05}},
        }
        write_json(project / "experiment.json", spec)
        write_json(project / "judgment-protocol.json", protocol)

        # Candidate A: row mean on dev_select is lower (0.25 vs 0.30), but group_mean is HIGHER (0.50 vs 0.30)!
        # Candidate B: row mean on dev_select is 0.30, group_mean is 0.30.
        # Grouped metric must select Candidate B!
        from popper.core import EVALUATORS

        state = {
            "spec": spec,
            "evaluator_id": "mae-v1",
            "evaluator_hash": digest(EVALUATORS["mae-v1"]),
            "input_hashes": {"dev.json": file_hash(dev_path)},
        }
        evaluator = IndependentEvaluator(project, eval_dir)

        pred_a = sub / "pred_a.json"
        # y=1 on 3 rows of group, y=2 on 1 row -> predicting 1.0 gives row errs [0,0,0,1] -> mean=0.25, group_mean=0.50
        write_json(pred_a, [{"id": r["id"], "prediction": 1.0} for r in dev_rows])
        # predicting 1.3 gives row errs [0.3, 0.3, 0.3, 0.7] -> wait: 0.3*3+0.7=1.6/4=0.4; group_mean=(0.3+0.7)/2=0.5!
        # Let's make B predict 1.2 on y=1 rows and 1.8 on y=2 rows -> errs all 0.2 on y=1?
        # Simpler: B predicts y + 0.3 on y=1 and y + 0.3 on y=2 -> mean=0.30, group_mean=0.30!
        pred_b = sub / "pred_b.json"
        write_json(pred_b, [{"id": r["id"], "prediction": r["y"] + 0.3} for r in dev_rows])

        folds_a = evaluator.score_dev_folds(
            state, "R-H-a", [{"seed": 17, "path": str(pred_a), "sha256": file_hash(pred_a)}],
            VALID_POLICY, groups=groups,
        )
        folds_b = evaluator.score_dev_folds(
            state, "R-H-b", [{"seed": 17, "path": str(pred_b), "sha256": file_hash(pred_b)}],
            VALID_POLICY, groups=groups,
        )
        write_json(eval_dir / "R-H-a" / "response.json", {"ok": True})
        write_json(eval_dir / "R-H-b" / "response.json", {"ok": True})
        assert folds_a["dev_select"]["mean"] < folds_b["dev_select"]["mean"]
        assert folds_b["dev_select"]["group_mean"] < folds_a["dev_select"]["group_mean"]

        store_rows = {
            "hypothesis": {"H-a": {"version": 1}, "H-b": {"version": 1}},
            "observation": {
                "O-a": {
                    "observation_id": "O-a", "hypothesis_id": "H-a", "hypothesis_version": 1,
                    "scope": "dev", "run_id": "R-H-a", "value": 99.0,
                    "artifact_id": str(eval_dir / "R-H-a" / "response.json"),
                },
                "O-b": {
                    "observation_id": "O-b", "hypothesis_id": "H-b", "hypothesis_version": 1,
                    "scope": "dev", "run_id": "R-H-b", "value": 99.0,
                    "artifact_id": str(eval_dir / "R-H-b" / "response.json"),
                },
            },
            "run": {"R-H-a": {"status": "succeeded"}, "R-H-b": {"status": "succeeded"}},
            "judgment": {
                "J-a": {
                    "hypothesis_id": "H-a", "hypothesis_version": 1, "scope": "dev",
                    "observation_refs": ["O-a"], "comparison_artifact": {"registered": True},
                    "evidence": {"candidate_mae": 0.1, "candidate_group_mae": 0.1}, "judgment_id": "J-a",
                },
                "J-b": {
                    "hypothesis_id": "H-b", "hypothesis_version": 1, "scope": "dev",
                    "observation_refs": ["O-b"], "comparison_artifact": {"registered": True},
                    "evidence": {"candidate_mae": 0.9, "candidate_group_mae": 0.9}, "judgment_id": "J-b",
                },
            },
            "study": {"S-grp": {"state_version": 1}},
        }
        store = SimpleNamespace(
            get=lambda kind, key: store_rows.get(kind, {}).get(key),
            list=lambda kind: list(store_rows.get(kind, {}).values()),
        )
        ctrl = SimpleNamespace(
            project=project,
            store=store,
            manifest={
                "metric": spec["metric"],
                "study_id": "S-grp",
                "candidate_hypothesis_ids": ["H-a", "H-b"],
                "configs": {"H-a": {"k": 1}, "H-b": {"k": 2}},
            },
            _verify_inputs=lambda: state,
        )
        selected = RegisteredProjectAdapter(ctrl).select_finalist()
        assert selected is not None
        assert selected["hypothesis_id"] == "H-b"
        assert selected["selection_receipt"]["selection_split"] == "dev_select"
        assert math.isclose(selected["dev_value"], 0.3, rel_tol=1e-9)


def test_ws2_group_mean_and_request_predictions_tamper_fail_closed(tmp_path):
    """Challenger regressions: tampering group_mean/slice group_mean or dev_folds predictions vs request.json fails closed."""
    from popper.core import EVALUATORS

    project = tmp_path / "project"
    eval_dir = tmp_path / "run_dir" / "evaluations"
    project.mkdir(parents=True)
    eval_dir.mkdir(parents=True)

    dev_rows = [
        {"id": "big-d1-0", "x": 0, "y": 1.0},
        {"id": "big-d1-1", "x": 1, "y": 1.0},
        {"id": "big-d1-2", "x": 2, "y": 1.0},
        {"id": "sml-d2-0", "x": 3, "y": 2.0},
        {"id": "big-s1-0", "x": 4, "y": 1.0},
        {"id": "big-s1-1", "x": 5, "y": 1.0},
        {"id": "big-s1-2", "x": 6, "y": 1.0},
        {"id": "sml-s2-0", "x": 7, "y": 2.0},
    ]
    groups = {
        "big-d1-0": "gA", "big-d1-1": "gA", "big-d1-2": "gA", "sml-d2-0": "gB",
        "big-s1-0": "gC", "big-s1-1": "gC", "big-s1-2": "gC", "sml-s2-0": "gD",
    }
    dev_path = project / "dev.json"
    write_json(dev_path, dev_rows)
    write_json(project / "test.json", [{"id": "t0", "x": 8, "y": 1.0}])

    spec = {
        "name": "tamper-group-and-preds",
        "objective": "Verify group_mean and bound request.json prediction tamper guards.",
        "metadata": {"planning_protocol": "research-runtime/v1"},
        "entrypoint": "model.py",
        "code_files": ["model.py"],
        "train": "train.json",
        "dev": "dev.json",
        "test": "test.json",
        "baseline": {"k": 0},
        "candidates": [{"k": 1}],
        "metric": {"name": "mae", "direction": "min"},
        "evaluator_id": "mae-v1",
        "seeds": [17],
        "budget": 1,
        "timeout_seconds": 30,
        "min_improvement": 0.05,
        "provenance_files": ["judgment-protocol.json"],
        "analysis_slices": [
            {"slice_id": "s1", "rule": {"kind": "id_prefix", "value": "big-"}},
            {"slice_id": "s2", "rule": {"kind": "id_prefix", "value": "sml-"}},
        ],
        "analysis_slice_splits": ["dev"],
        "dev_split_policy": VALID_POLICY,
    }
    protocol = {
        "schema": "paired-unit-ci/v1",
        "metric": {"name": "mae", "direction": "min"},
        "model_seed": 17,
        "groups": groups,
        "primary_dev_prefix": "",
        "analysis_scopes": {"dev:slice:s1": "big-", "dev:slice:s2": "sml-"},
        "hypothesis_predictions": {"H-a": {"operator": "gt", "threshold": 0.05}},
    }
    write_json(project / "experiment.json", spec)
    write_json(project / "judgment-protocol.json", protocol)

    state = {
        "spec": spec,
        "evaluator_id": "mae-v1",
        "evaluator_hash": digest(EVALUATORS["mae-v1"]),
        "input_hashes": {"dev.json": file_hash(dev_path)},
    }
    evaluator = IndependentEvaluator(project, eval_dir)

    pred_a = tmp_path / "pred_a.json"
    write_json(pred_a, [{"id": r["id"], "prediction": 1.0} for r in dev_rows])
    pred_alt = tmp_path / "pred_alt.json"
    write_json(pred_alt, [{"id": r["id"], "prediction": r["y"]} for r in dev_rows])

    preds_a = [{"seed": 17, "path": str(pred_a), "sha256": file_hash(pred_a)}]
    preds_alt = [{"seed": 17, "path": str(pred_alt), "sha256": file_hash(pred_alt)}]

    # Produce both real request.json/response.json AND dev_folds.request.json/dev_folds.json
    obs_resp = evaluator.score_artifacts(state, "dev", "R-H-a", preds_a)
    folds_resp = evaluator.score_dev_folds(state, "R-H-a", preds_a, VALID_POLICY, groups=groups)
    assert "per_seed_group_mean" in folds_resp["dev_select"]
    assert "per_seed_group_mean" in folds_resp["dev_select"]["slices"][0]

    store_rows = {
        "hypothesis": {"H-a": {"version": 1}},
        "observation": {
            "O-a": {
                "observation_id": "O-a", "hypothesis_id": "H-a", "hypothesis_version": 1,
                "scope": "dev", "run_id": "R-H-a", "value": obs_resp["mean"],
                "artifact_id": obs_resp["artifact_id"],
                "artifact_sha256": obs_resp["artifact_sha256"],
            },
        },
        "run": {"R-H-a": {"status": "succeeded"}},
        "judgment": {
            "J-a": {
                "hypothesis_id": "H-a", "hypothesis_version": 1, "scope": "dev",
                "observation_refs": ["O-a"], "comparison_artifact": {"registered": True},
                "evidence": {"candidate_mae": obs_resp["mean"]}, "judgment_id": "J-a",
            },
        },
        "study": {"S-tmp": {"state_version": 1}},
    }
    store = SimpleNamespace(
        get=lambda kind, key: store_rows.get(kind, {}).get(key),
        list=lambda kind: list(store_rows.get(kind, {}).values()),
    )
    ctrl = SimpleNamespace(
        project=project,
        store=store,
        manifest={
            "metric": spec["metric"],
            "study_id": "S-tmp",
            "candidate_hypothesis_ids": ["H-a"],
            "configs": {"H-a": {"k": 1}},
        },
        _verify_inputs=lambda: state,
    )

    folds_json_path = eval_dir / "R-H-a" / "dev_folds.json"
    folds_req_path = eval_dir / "R-H-a" / "dev_folds.request.json"
    orig_folds = read_json(folds_json_path)
    orig_req = read_json(folds_req_path)

    # 1. Tamper dev_select.group_mean only (leaving per_seed, mean, std, per_seed_group_mean intact)
    bad_gm = copy.deepcopy(orig_folds)
    bad_gm["dev_select"]["group_mean"] = 0.01
    write_json(folds_json_path, bad_gm)
    with pytest.raises(ProtocolError):
        evaluator.score_dev_folds(state, "R-H-a", preds_a, VALID_POLICY, groups=groups)
    with pytest.raises(ProtocolError):
        RegisteredProjectAdapter(ctrl).select_finalist()

    # 2. Tamper dev_select.slices[0].group_mean only
    bad_slice_gm = copy.deepcopy(orig_folds)
    bad_slice_gm["dev_select"]["slices"][0]["group_mean"] = 0.99
    write_json(folds_json_path, bad_slice_gm)
    with pytest.raises(ProtocolError):
        evaluator.score_dev_folds(state, "R-H-a", preds_a, VALID_POLICY, groups=groups)
    with pytest.raises(ProtocolError):
        RegisteredProjectAdapter(ctrl).select_finalist()

    # Restore valid dev_folds.json before testing request prediction binding
    write_json(folds_json_path, orig_folds)

    # 3. Tamper dev_folds.request.json["predictions"] (and even re-evaluate dev_folds.json so response matches request!)
    tampered_req = {**orig_req, "predictions": preds_alt}
    re_evaluated = evaluate_dev_folds_request(tampered_req)
    write_json(folds_req_path, tampered_req)
    write_json(folds_json_path, re_evaluated)
    with pytest.raises(ProtocolError, match="predictions differ"):
        RegisteredProjectAdapter(ctrl).select_finalist()


def test_ws2_smoke_skips_folds_and_failed_candidate_records_failure_diag(tmp_path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    project.mkdir(parents=True)
    # model.py works for degree=0 and degree=1, raises on degree=2 (failure diagnostic test)
    (project / "model.py").write_text(
        "import argparse, json\n"
        "from pathlib import Path\n"
        "p = argparse.ArgumentParser()\n"
        "for k in ('train', 'input', 'output', 'config', 'seed'):\n"
        "    p.add_argument('--' + k, required=True)\n"
        "args = p.parse_args()\n"
        "cfg = json.loads(Path(args.config).read_text())\n"
        "if cfg['degree'] == 2:\n"
        "    raise RuntimeError(r'C:\\secret\\crash holdout_labels=leak')\n"
        "rows = json.loads(Path(args.input).read_text())\n"
        "out = [{'id': r['id'], 'prediction': float(r['x']) * cfg['degree']} for r in rows]\n"
        "Path(args.output).write_text(json.dumps(out))\n",
        encoding="utf-8",
    )
    write_json(project / "train.json", [{"id": f"tr-{i}", "x": float(i), "y": float(i)} for i in range(6)])
    write_json(project / "dev.json", [{"id": f"dv-{i}", "x": float(10 + i), "y": float(10 + i)} for i in range(8)])
    write_json(project / "test.json", [{"id": f"ts-{i}", "x": float(20 + i), "y": float(20 + i)} for i in range(4)])

    spec = {
        "name": "smoke-and-fail",
        "objective": "Verify dev:smoke skips folds/DIAG and failed candidate records failure DIAG.",
        "metadata": {"planning_protocol": "research-runtime/v1"},
        "entrypoint": "model.py",
        "code_files": ["model.py"],
        "train": "train.json",
        "dev": "dev.json",
        "test": "test.json",
        "baseline": {"degree": 0},
        "candidates": [{"degree": 1}, {"degree": 2}],
        "metric": {"name": "mse", "direction": "min"},
        "seeds": [11, 29],
        "budget": 2,
        "timeout_seconds": 30,
        "min_improvement": 0.05,
        "dev_split_policy": VALID_POLICY,
    }
    write_json(project / "experiment.json", spec)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=6)

    c = ResearchController(run_dir)
    try:
        hid_ok, hid_fail = c.manifest["candidate_hypothesis_ids"][:2]
        # 1. Failed candidate execution records sanitized failure DIAG-*
        ver = c.store.get("study", c.manifest["study_id"])["state_version"]
        with pytest.raises(ProtocolError):
            c.execute_registered_candidate(hid_fail, expected_version=ver, trusted_local=True)
        fail_diags = [d for d in load_diagnostics(run_dir) if d["hypothesis_id"] == hid_fail]
        assert len(fail_diags) == 1
        assert fail_diags[0]["execution_failure_mode"] is not None
        assert "holdout_labels" not in json.dumps(fail_diags[0])
        assert "C:\\" not in json.dumps(fail_diags[0])

        # 2. Ladder fidelity implement() runs dev:smoke first, skipping score_dev_folds & DIAG-* on smoke
        from popper.research.revisions import CodeEdit

        class _TouchHarness:
            name = "test-harness"
            model = None

            @staticmethod
            def propose_revision(_q, _h, _cfg, code_files, **_kw):
                orig = code_files[0]
                updated = orig["content"].replace(
                    "float(r['x']) * cfg['degree']",
                    "float(r['x']) * int(cfg['degree'])",
                )
                return {
                    "rationale": "Executable edit for ladder smoke test",
                    "edits": [CodeEdit(orig["path"], updated, orig["sha256"])],
                }

        c.harness = _TouchHarness()
        outcome = c.implement(hid_ok, fidelity="ladder")
        full_run_id = outcome["observation"]["run_id"]
        smoke_eval_dir = run_dir / "evaluations" / f"{full_run_id}-smoke"
        full_eval_dir = run_dir / "evaluations" / full_run_id
        assert smoke_eval_dir.is_dir()
        assert not (smoke_eval_dir / "dev_folds.json").exists()
        assert (full_eval_dir / "dev_folds.json").is_file()
        ok_diags = [d for d in load_diagnostics(run_dir) if d["hypothesis_id"] == hid_ok]
        assert len(ok_diags) == 1
        assert ok_diags[0]["run_id"] == full_run_id
        assert ok_diags[0]["source_split"] == "dev_diag"
    finally:
        c.close()
