"""Black-box and adversarial tests for the leak-free DIAG-* diagnostics engine (M4-1-G2)."""
from __future__ import annotations

import json
import math
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from popper.core import ProtocolError, canonical, digest, file_hash, read_json, write_json
from popper.research.diagnostics import (
    DIAG_CONTEXT_MAX_BYTES,
    DIAG_CONTEXT_MAX_ENTRIES,
    DIAG_CONTEXT_SCHEMA,
    DIAG_MAX_BYTES,
    DIAG_SCHEMA,
    FEATURE_SIGNALS_CAP,
    SLICE_COMPARISON_CAP,
    WORST_SUBGROUPS_CAP,
    assert_dev_path_safe,
    assert_dev_split_scope,
    diagnostic_ids,
    generate_and_store_diagnostics,
    load_diagnostics,
    project_diagnostics_context,
    record_failure_diagnostic,
)


def _write_preds(path: Path, rows: list[dict]) -> dict:
    write_json(path, rows)
    return {"seed": 17, "path": str(path), "sha256": file_hash(path)}


def _setup_dev_project(
    tmp_path: Path,
    *,
    evaluator_id: str = "mae-v1",
    metric: dict | None = None,
    dev_rows: list[dict] | None = None,
    spec_extra: dict | None = None,
    protocol: dict | None = None,
    test_rel: str = "test.json",
) -> tuple[Path, Path, dict, dict]:
    project = tmp_path / "project"
    run_dir = tmp_path / "run_dir"
    project.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir(parents=True, exist_ok=True)

    if metric is None:
        metric = {"name": "mae", "direction": "min"}
    if dev_rows is None:
        dev_rows = [
            {"id": f"r-{i}", "x": float(i), "y": float(i) * 0.5}
            for i in range(12)
        ]

    dev_path = project / "dev.json"
    test_path = project / test_rel
    test_path.parent.mkdir(parents=True, exist_ok=True)
    write_json(dev_path, dev_rows)
    write_json(test_path, [{"id": "holdout-0", "x": 99.0, "y": 999.0}])
    write_json(project / "oracle-private.json", {"hidden_truth": "secret"})

    spec = {
        "name": "diag-fixture",
        "objective": "Test residual diagnostics",
        "entrypoint": "model.py",
        "code_files": ["model.py"],
        "train": "train.json",
        "dev": "dev.json",
        "test": test_rel,
        "baseline": {"kind": "base"},
        "candidates": [{"kind": "cand"}],
        "metric": metric,
        "evaluator_id": evaluator_id,
        "seeds": [17],
        "budget": 2,
        "timeout_seconds": 30,
        "min_improvement": 0.05,
    }
    if spec_extra:
        spec.update(spec_extra)

    input_hashes = {"dev.json": file_hash(dev_path)}
    if protocol is not None:
        proto_path = project / "judgment-protocol.json"
        write_json(proto_path, protocol)
        spec.setdefault("provenance_files", [])
        if "judgment-protocol.json" not in spec["provenance_files"]:
            spec["provenance_files"].append("judgment-protocol.json")
        input_hashes["judgment-protocol.json"] = file_hash(proto_path)

    write_json(project / "experiment.json", spec)
    return project, run_dir, spec, input_hashes


def test_diag_id_determinism_idempotency_and_conflict_detection(tmp_path):
    project, run_dir, spec, input_hashes = _setup_dev_project(tmp_path)
    dev_rows = read_json(project / "dev.json")
    cand_pred = _write_preds(
        run_dir / "preds-cand.json",
        [{"id": r["id"], "prediction": r["y"] + 0.25} for r in dev_rows],
    )
    base_pred = _write_preds(
        run_dir / "preds-base.json",
        [{"id": r["id"], "prediction": r["y"] + 1.0} for r in dev_rows],
    )

    kwargs = dict(
        run_dir=run_dir,
        project=project,
        spec=spec,
        study_id="S-det",
        run_id="RUN-1",
        design_id="D-1",
        hypothesis_id="H-cand-1",
        hypothesis_version=1,
        input_hashes=input_hashes,
        evaluator_id="mae-v1",
        predictions=[cand_pred],
        baseline_run_id="RUN-base",
        baseline_predictions=[base_pred],
    )
    first = generate_and_store_diagnostics(**kwargs)
    assert first["schema"] == DIAG_SCHEMA
    assert first["trust"] == "unverified_diagnostic_attribution"
    assert first["diag_id"].startswith("DIAG-")
    assert len(first["diag_id"]) == len("DIAG-") + 16

    diag_file = run_dir / "diagnostics" / f"{first['diag_id']}.json"
    assert diag_file.is_file()
    assert len(canonical(first).encode("utf-8")) <= DIAG_MAX_BYTES

    # Second identical call is write-once idempotent.
    second = generate_and_store_diagnostics(**kwargs)
    assert second == first

    # Different run_dir with identical inputs yields exact same diag_id & payload.
    run_dir_2 = tmp_path / "run_dir_2"
    run_dir_2.mkdir()
    third = generate_and_store_diagnostics(**{**kwargs, "run_dir": run_dir_2})
    assert third["diag_id"] == first["diag_id"]
    assert third == first

    # Tampering existing DIAG-*.json triggers ProtocolError conflict detection.
    tampered = dict(first)
    tampered["n_rows"] = 999
    write_json(diag_file, tampered)
    with pytest.raises(ProtocolError, match="conflict"):
        generate_and_store_diagnostics(**kwargs)


def test_diag_8kb_cap_and_context_16kb_8_entry_bounds_and_empty_dir(tmp_path):
    empty_run = tmp_path / "empty_run"
    empty_run.mkdir()
    empty_ctx = project_diagnostics_context(empty_run)
    assert empty_ctx == {
        "schema": DIAG_CONTEXT_SCHEMA,
        "trust": "unverified_diagnostic_attribution",
        "cannot_substitute_for_observation_or_claim": True,
        "entries": [],
        "truncated": False,
    }
    # Strictly read-only: must not create diagnostics/ when absent.
    assert not (empty_run / "diagnostics").exists()
    assert load_diagnostics(empty_run) == []
    assert diagnostic_ids(empty_run) == []

    # Build a dense artifact with 16 slices & 24 long-named features to trigger trimming <= 8192 B.
    dev_rows = [
        {
            "id": f"s{i % 16}-row-{i}",
            "features": [float((i + j) % 7) for j in range(24)],
            "y": float(i),
        }
        for i in range(64)
    ]
    slices = [
        {"slice_id": f"s{k}", "rule": {"kind": "id_prefix", "value": f"s{k}-"}}
        for k in range(16)
    ]
    feature_schema = [
        {"index": j, "name": f"very_long_descriptive_feature_name_{j}_" + ("x" * 40)}
        for j in range(24)
    ]
    project, run_dir, spec, input_hashes = _setup_dev_project(
        tmp_path,
        evaluator_id="vector-mae-v1",
        metric={"name": "mae", "direction": "min"},
        dev_rows=dev_rows,
        spec_extra={"analysis_slices": slices, "analysis_slice_splits": ["dev"], "feature_schema": feature_schema},
    )
    cand_pred = _write_preds(
        run_dir / "preds-cand.json",
        [{"id": r["id"], "prediction": r["y"] + (r["features"][2] * 0.5)} for r in dev_rows],
    )
    base_pred = _write_preds(
        run_dir / "preds-base.json",
        [{"id": r["id"], "prediction": r["y"] + 1.5} for r in dev_rows],
    )

    # Generate 10 distinct DIAG-* entries so context caps at 8 entries and <= 16384 bytes.
    artifacts = []
    for idx in range(10):
        art = generate_and_store_diagnostics(
            run_dir=run_dir,
            project=project,
            spec=spec,
            study_id="S-cap",
            run_id=f"RUN-{idx}",
            design_id=f"D-{idx}",
            hypothesis_id=f"H-{idx:02d}",
            hypothesis_version=1,
            input_hashes=input_hashes,
            evaluator_id="vector-mae-v1",
            predictions=[cand_pred],
            baseline_run_id="RUN-base",
            baseline_predictions=[base_pred],
        )
        encoded = canonical(art).encode("utf-8")
        assert len(encoded) <= DIAG_MAX_BYTES
        assert len(art["worst_subgroups"]) <= WORST_SUBGROUPS_CAP
        assert len(art["slice_comparison"]) <= SLICE_COMPARISON_CAP
        assert len(art["feature_error_signals"]) <= FEATURE_SIGNALS_CAP
        artifacts.append(art)

    ctx = project_diagnostics_context(run_dir)
    assert ctx["schema"] == DIAG_CONTEXT_SCHEMA
    assert ctx["trust"] == "unverified_diagnostic_attribution"
    assert ctx["cannot_substitute_for_observation_or_claim"] is True
    assert ctx["truncated"] is True
    assert len(ctx["entries"]) <= DIAG_CONTEXT_MAX_ENTRIES
    assert len(canonical(ctx).encode("utf-8")) <= DIAG_CONTEXT_MAX_BYTES
    for entry in ctx["entries"]:
        assert len(entry["worst_subgroups"]) <= 3
        assert len(entry["slice_comparison"]) <= 4
        assert len(entry["feature_error_signals"]) <= 5


def test_domain_residuals_t02_slice_divergence_and_feature_signal(tmp_path):
    # T02-style shifted regression: s1 (source-) low error, s2 (independent-) high error driven by f2.
    dev_rows = []
    cand_rows = []
    base_rows = []
    features_map = {}
    for i in range(40):
        if i < 20:
            rid = f"source-{i}"
            f0, f1, f2 = float(i % 5), 1.0, 0.1 * i
            y = f0 + f1
            c_pred = y + 0.1
            b_pred = y + 0.8
        else:
            rid = f"independent-{i}"
            f0, f1, f2 = float(i % 5), 1.0, float(i - 19)
            y = f0 + f1
            # Error correlates strongly with f2 on independent slice
            c_pred = y + 0.25 * f2
            b_pred = y + 0.30 * f2
        dev_rows.append({"id": rid, "x": i, "y": y})
        features_map[str(i)] = [f0, f1, f2]
        cand_rows.append({"id": rid, "prediction": c_pred})
        base_rows.append({"id": rid, "prediction": b_pred})

    protocol = {
        "schema": "paired-unit-ci/v1",
        "metric": {"name": "mae", "direction": "min"},
        "features": features_map,
        "feature_schema": [{"index": 0, "name": "f0"}, {"index": 1, "name": "f1"}, {"index": 2, "name": "f2"}],
        "analysis_scopes": {"dev:slice:s1": "source-", "dev:slice:s2": "independent-"},
        "primary_dev_prefix": "independent-",
    }
    project, run_dir, spec, input_hashes = _setup_dev_project(
        tmp_path,
        evaluator_id="mae-v1",
        metric={"name": "mae", "direction": "min"},
        dev_rows=dev_rows,
        spec_extra={
            "analysis_slices": [
                {"slice_id": "s1", "rule": {"kind": "id_prefix", "value": "source-"}},
                {"slice_id": "s2", "rule": {"kind": "id_prefix", "value": "independent-"}},
            ],
            "analysis_slice_splits": ["dev"],
        },
        protocol=protocol,
    )
    cand_pred = _write_preds(run_dir / "cand.json", cand_rows)
    base_pred = _write_preds(run_dir / "base.json", base_rows)

    art = generate_and_store_diagnostics(
        run_dir=run_dir,
        project=project,
        spec=spec,
        study_id="S-t02",
        run_id="RUN-t02",
        design_id="D-t02",
        hypothesis_id="H-t02",
        input_hashes=input_hashes,
        evaluator_id="mae-v1",
        predictions=[cand_pred],
        baseline_run_id="RUN-base",
        baseline_predictions=[base_pred],
    )
    assert art["residual_quantiles"]["error_definition"] == "abs_error"
    assert art["worst_subgroups"][0]["slice_id"] == "s2"
    assert art["worst_subgroups"][0]["candidate_error"] > art["worst_subgroups"][1]["candidate_error"]
    by_slice = {s["slice_id"]: s for s in art["slice_comparison"]}
    assert by_slice["s1"]["relative_improvement"] > by_slice["s2"]["relative_improvement"]
    assert art["feature_error_signals"][0]["feature_name"] == "f2"
    assert art["feature_error_signals"][0]["abs_error_corr"] > 0.7


def test_domain_residuals_plain_mse_nomad_pizza_classification_and_staged(tmp_path):
    # 1. Plain scalar mse-v1 without judgment-protocol.json (uses row["x"]).
    p1 = tmp_path / "mse"
    proj1, run1, spec1, ih1 = _setup_dev_project(
        p1,
        evaluator_id="mse-v1",
        metric={"name": "mse", "direction": "min"},
        dev_rows=[{"id": f"m-{i}", "x": float(i), "y": float(i)} for i in range(6)],
    )
    pred1 = _write_preds(
        run1 / "p.json",
        [{"id": f"m-{i}", "prediction": float(i) + (0.5 if i >= 3 else 0.0)} for i in range(6)],
    )
    art1 = generate_and_store_diagnostics(
        run_dir=run1, project=proj1, spec=spec1, study_id="S-mse", run_id="R-1",
        design_id="D-1", hypothesis_id="H-1", input_hashes=ih1, evaluator_id="mse-v1", predictions=[pred1],
    )
    assert art1["residual_quantiles"]["error_definition"] == "squared_error"
    assert math.isclose(art1["residual_quantiles"]["mean"], 0.125, rel_tol=1e-9)
    assert art1["feature_error_signals"][0]["feature_name"] == "x"
    assert art1["worst_subgroups"][0]["kind"] == "auto_subgroup"

    # 2. mlebench-nomad-rmsle-v1 (2-element list target/prediction).
    p2 = tmp_path / "nomad"
    nomad_rows = [
        {"id": f"n-{i}", "features": [float(i), float(i * 2)], "y": [1.0 + i * 0.1, 2.0 + i * 0.2]}
        for i in range(6)
    ]
    proj2, run2, spec2, ih2 = _setup_dev_project(
        p2, evaluator_id="mlebench-nomad-rmsle-v1",
        metric={"name": "nomad_mean_rmsle", "direction": "min"}, dev_rows=nomad_rows,
    )
    pred2 = _write_preds(
        run2 / "p.json",
        [{"id": r["id"], "prediction": [r["y"][0] + 0.5, r["y"][1] + 0.5]} for r in nomad_rows],
    )
    art2 = generate_and_store_diagnostics(
        run_dir=run2, project=proj2, spec=spec2, study_id="S-nom", run_id="R-2",
        design_id="D-2", hypothesis_id="H-2", input_hashes=ih2,
        evaluator_id="mlebench-nomad-rmsle-v1", predictions=[pred2],
    )
    assert art2["residual_quantiles"]["error_definition"] == "mean_abs_log1p_error"
    assert art2["residual_quantiles"]["mean"] > 0.0
    assert len(art2["feature_error_signals"]) == 2

    # 3. mlebench-pizza-auc-v1 (probabilistic classification).
    p3 = tmp_path / "pizza"
    pizza_rows = [
        {"id": f"pz-{i}", "text": f"request {i}", "label": i % 2}
        for i in range(6)
    ]
    proj3, run3, spec3, ih3 = _setup_dev_project(
        p3, evaluator_id="mlebench-pizza-auc-v1",
        metric={"name": "pizza_roc_auc", "direction": "max"}, dev_rows=pizza_rows,
    )
    pred3 = _write_preds(
        run3 / "p.json",
        [{"id": r["id"], "prediction": 0.9 if r["label"] == 1 else 0.2} for r in pizza_rows],
    )
    art3 = generate_and_store_diagnostics(
        run_dir=run3, project=proj3, spec=spec3, study_id="S-piz", run_id="R-3",
        design_id="D-3", hypothesis_id="H-3", input_hashes=ih3,
        evaluator_id="mlebench-pizza-auc-v1", predictions=[pred3],
    )
    assert art3["residual_quantiles"]["error_definition"] == "abs_prob_error"
    assert {g["slice_id"] for g in art3["worst_subgroups"]} == {"label:0", "label:1"}

    # 4. binary-f1-v1 (discrete classification -> zero_one_error).
    p4 = tmp_path / "bf1"
    bf1_rows = [
        {"id": f"b-{i}", "features": [float(i), float(i % 2)], "label": i % 2}
        for i in range(6)
    ]
    proj4, run4, spec4, ih4 = _setup_dev_project(
        p4, evaluator_id="binary-f1-v1",
        metric={"name": "f1", "direction": "max"}, dev_rows=bf1_rows,
    )
    pred4 = _write_preds(
        run4 / "p.json",
        [{"id": r["id"], "prediction": 1} for r in bf1_rows],
    )
    art4 = generate_and_store_diagnostics(
        run_dir=run4, project=proj4, spec=spec4, study_id="S-bf1", run_id="R-4",
        design_id="D-4", hypothesis_id="H-4", input_hashes=ih4,
        evaluator_id="binary-f1-v1", predictions=[pred4],
    )
    assert art4["residual_quantiles"]["error_definition"] == "zero_one_error"
    assert math.isclose(art4["residual_quantiles"]["mean"], 0.5, rel_tol=1e-9)

    # 5. staged_artifacts (algorithm-throughput-v1) graceful degradation.
    p5 = tmp_path / "staged"
    staged_rows = [{"id": "w1", "n": 40}, {"id": "w2", "n": 80}]
    proj5, run5, spec5, ih5 = _setup_dev_project(
        p5, evaluator_id="algorithm-throughput-v1",
        metric={"name": "throughput", "direction": "max"}, dev_rows=staged_rows,
    )
    art5 = generate_and_store_diagnostics(
        run_dir=run5, project=proj5, spec=spec5, study_id="S-stg", run_id="R-5",
        design_id="D-5", hypothesis_id="H-5", input_hashes=ih5,
        evaluator_id="algorithm-throughput-v1", predictions=None,
    )
    assert art5["diag_id"].startswith("DIAG-")
    assert art5["residual_quantiles"] == {}
    assert art5["feature_error_signals"] == []
    assert art5["execution_failure_mode"]["error_type"] == "unsupported_task_shape"


def test_record_failure_diagnostic_sanitizes_paths_and_tokens(tmp_path):
    run_dir = tmp_path / "fail_run"
    run_dir.mkdir()
    raw_reason = (
        r"Crash at C:\Users\alice\secret\model.py and /home/alice/repo/test.json "
        r"and \\server\share\oracle-private.json with holdout_labels=123 "
        r"and popper_api_key=sk-secret " + ("z" * 400)
    )
    art = record_failure_diagnostic(
        run_dir=run_dir,
        study_id="S-fail",
        run_id="RUN-fail",
        design_id="D-fail",
        hypothesis_id="H-fail",
        hypothesis_version=2,
        evaluator_id="mae-v1",
        error_type="RevisionExecutionError",
        stage="worker_execution",
        reason=raw_reason,
        non_finite_count=3,
        source_split="dev",
    )
    mode = art["execution_failure_mode"]
    assert mode["error_type"] == "RevisionExecutionError"
    assert mode["stage"] == "worker_execution"
    assert mode["non_finite_count"] == 3
    assert len(mode["reason"]) <= 240
    for leaked in ("Users", "/home/alice", "server", "holdout_labels", "popper_api_key", "oracle-private.json"):
        assert leaked not in mode["reason"]
    assert "<path>" in mode["reason"]
    assert "<redacted>" in mode["reason"]

    # Idempotent replay
    again = record_failure_diagnostic(
        run_dir=run_dir,
        study_id="S-fail",
        run_id="RUN-fail",
        design_id="D-fail",
        hypothesis_id="H-fail",
        hypothesis_version=2,
        evaluator_id="mae-v1",
        error_type="RevisionExecutionError",
        stage="worker_execution",
        reason=raw_reason,
        non_finite_count=3,
        source_split="dev",
    )
    assert again == art

    # Reject confirmation/test split or scope
    with pytest.raises(ProtocolError):
        record_failure_diagnostic(
            run_dir=run_dir, study_id="S-fail", run_id="R2", design_id="D2",
            hypothesis_id="H2", evaluator_id="mae-v1", error_type="E",
            stage="s", reason="r", split="test",
        )
    with pytest.raises(ProtocolError):
        record_failure_diagnostic(
            run_dir=run_dir, study_id="S-fail", run_id="R3", design_id="D3",
            hypothesis_id="H3", evaluator_id="mae-v1", error_type="E",
            stage="s", reason="r", scope="confirmation",
        )


def test_leak_block_guards_splits_paths_symlinks_reparse_and_forbidden_keys(tmp_path):
    # 1. Split and scope rejections
    for bad_split in ("test", "confirmation", "holdout"):
        with pytest.raises(ProtocolError):
            assert_dev_split_scope(split=bad_split)
    for bad_scope in ("test", "test:slice:s1", "confirmation", "confirmation:slice:s1"):
        with pytest.raises(ProtocolError):
            assert_dev_split_scope(scope=bad_scope)

    # 2. Subdirectory test split in spec["test"] and forbidden filenames
    project, run_dir, spec, input_hashes = _setup_dev_project(
        tmp_path, test_rel="splits/holdout.json"
    )
    for forbidden_target in (
        project / "splits" / "holdout.json",
        project / "test.json",
        project / "oracle-private.json",
        project / ".popper-intake" / "holdout-seal.json",
        project / "holdout.sqlite",
    ):
        with pytest.raises(ProtocolError):
            assert_dev_path_safe(forbidden_target, project=project, spec=spec, run_dir=run_dir)

    # Attempting generate_and_store_diagnostics with split="test" or spec["dev"] pointing to holdout fails closed.
    with pytest.raises(ProtocolError):
        generate_and_store_diagnostics(
            run_dir=run_dir, project=project, spec=spec, study_id="S-l", run_id="R-l",
            design_id="D-l", hypothesis_id="H-l", input_hashes=input_hashes,
            evaluator_id="mae-v1", predictions=[], split="test",
        )
    bad_spec = {**spec, "dev": "splits/holdout.json"}
    with pytest.raises(ProtocolError):
        generate_and_store_diagnostics(
            run_dir=run_dir, project=project, spec=bad_spec, study_id="S-l", run_id="R-l",
            design_id="D-l", hypothesis_id="H-l",
            input_hashes={"splits/holdout.json": file_hash(project / "splits" / "holdout.json")},
            evaluator_id="mae-v1", predictions=[],
        )

    # 3. Symlink test (real symlink if OS allows, plus mocked is_symlink)
    link_path = project / "dev-link.json"
    try:
        link_path.symlink_to(project / "dev.json")
        with pytest.raises(ProtocolError, match="Symlink or reparse"):
            assert_dev_path_safe(link_path, project=project, spec=spec, run_dir=run_dir)
    except OSError:
        pass

    dev_file = project / "dev.json"
    with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda p: p.name == "dev.json"):
        with pytest.raises(ProtocolError, match="Symlink or reparse"):
            assert_dev_path_safe(dev_file, project=project, spec=spec, run_dir=run_dir)

    # 4. Windows reparse point (st_file_attributes & 0x400)
    real_lstat = Path.lstat

    def fake_lstat(self):
        res = real_lstat(self)
        if self == dev_file:
            return os.stat_result(
                (res.st_mode, res.st_ino, res.st_dev, res.st_nlink, res.st_uid, res.st_gid, res.st_size,
                 res.st_atime, res.st_mtime, res.st_ctime),
                {"st_file_attributes": 0x400} if hasattr(os.stat_result, "st_file_attributes") else {},
            ) if False else type(
                "_FakeStat", (), {"st_mode": res.st_mode, "st_file_attributes": 0x400}
            )()
        return res

    with patch.object(Path, "lstat", autospec=True, side_effect=fake_lstat):
        with pytest.raises(ProtocolError, match="Symlink or reparse"):
            assert_dev_path_safe(dev_file, project=project, spec=spec, run_dir=run_dir)

    # 5. Forbidden JSON keys and absolute host path rejection in projected diagnostics
    bad_diag_dir = run_dir / "diagnostics"
    bad_diag_dir.mkdir(exist_ok=True)
    bad_id = "DIAG-" + ("a" * 16)
    write_json(
        bad_diag_dir / f"{bad_id}.json",
        {
            "schema": DIAG_SCHEMA,
            "diag_id": bad_id,
            "trust": "unverified_diagnostic_attribution",
            "holdout_rows": [{"id": "leak"}],
        },
    )
    assert load_diagnostics(run_dir) == []
    assert project_diagnostics_context(run_dir)["entries"] == []


def test_assert_dev_path_safe_hostile_unc_escape_oserror_and_valid_paths(tmp_path):
    project, run_dir, spec, _ = _setup_dev_project(tmp_path)

    # 1. UNC / network paths raise ProtocolError (never FileNotFoundError)
    for unc_path in (r"\\server\share\x.json", "//server/share/x.json"):
        with pytest.raises(ProtocolError, match="UNC/network path"):
            assert_dev_path_safe(unc_path, project=project, spec=spec, run_dir=run_dir)

    # 2. Out-of-tree absolute paths raise ProtocolError when both project and run_dir are provided
    for abs_path in ("C:/abs.json", "/tmp/abs.json"):
        with pytest.raises(ProtocolError, match="escapes project and run_dir"):
            assert_dev_path_safe(abs_path, project=project, spec=spec, run_dir=run_dir)

    # 3. OSError during Path.resolve() is wrapped in ProtocolError
    target = project / "dev.json"
    with patch.object(Path, "resolve", autospec=True, side_effect=OSError("mocked resolve failure")):
        with pytest.raises(ProtocolError, match="Failed to resolve"):
            assert_dev_path_safe(target, project=project, spec=spec, run_dir=run_dir)

    # 4. Valid relative project paths and valid run_dir paths resolve cleanly
    rel_resolved = assert_dev_path_safe("data/dev.json", project=project, spec=spec, run_dir=run_dir)
    assert rel_resolved == (project / "data" / "dev.json").resolve()

    eval_folds = run_dir / "evaluations" / "RUN-1" / "dev_folds.json"
    eval_folds.parent.mkdir(parents=True, exist_ok=True)
    eval_folds.write_text("{}", encoding="utf-8")
    run_resolved = assert_dev_path_safe(eval_folds, project=project, spec=spec, run_dir=run_dir)
    assert run_resolved == eval_folds.resolve()
