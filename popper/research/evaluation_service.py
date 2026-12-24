"""Independent, hash-bound scoring service for development evaluations."""
from __future__ import annotations

import argparse
import math
import re
import statistics
import subprocess
import sys
from pathlib import Path

from ..core import (EVALUATORS, ProtocolError, canonical, dataset, digest, evaluator_metric,
                    evaluator_pack, file_hash, read_json, repeat_values, score, write_json)
from .diagnostics import (
    _normalize_slices as _normalize_fold_slices,
    assert_dev_path_safe,
    assert_dev_split_scope,
    partition_dev_rows,
    row_error,
    row_group_key,
    validate_dev_split_policy,
)


SERVICE_VERSION = "research-evaluator-v3"
DEV_FOLDS_SCHEMA = "dev-folds/v1"


def scoring_code_hash():
    """Bind the scoring implementation and this service source."""
    return digest({"core.py": file_hash(Path(__file__).resolve().parents[1] / "core.py"),
                   "evaluation_service.py": file_hash(Path(__file__))})


def _request_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value):
        raise ProtocolError("request_id must be a safe single-component identifier")


def _prediction_manifest(predictions, expected_seeds):
    if (not isinstance(expected_seeds, list) or not expected_seeds
            or any(type(seed) is not int for seed in expected_seeds)
            or len(set(expected_seeds)) != len(expected_seeds)):
        raise ProtocolError("expected_seeds must be a unique nonempty integer list")
    if not isinstance(predictions, list):
        raise ProtocolError("predictions must be a list")
    by_seed = {}
    for item in predictions:
        if (not isinstance(item, dict) or set(item) != {"seed", "path", "sha256"}
                or type(item["seed"]) is not int or item["seed"] in by_seed
                or not isinstance(item["path"], str) or not item["path"]
                or not isinstance(item["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])):
            raise ProtocolError("prediction manifest is malformed or has duplicate seeds")
        by_seed[item["seed"]] = item
    if set(by_seed) != set(expected_seeds):
        raise ProtocolError("prediction seeds do not match expected_seeds")
    return [by_seed[seed] for seed in expected_seeds]


def _analysis_slices(value, evaluator_id):
    if not isinstance(value, list) or not value or len(value) > 16:
        raise ProtocolError("analysis_slices must contain 1-16 registered slices")
    seen = set()
    normalized = []
    for item in value:
        if (not isinstance(item, dict) or set(item) != {"slice_id", "rule"}
                or not isinstance(item["slice_id"], str)
                or not re.fullmatch(r"s[0-9]{1,2}", item["slice_id"])
                or item["slice_id"] in seen or not isinstance(item["rule"], dict)):
            raise ProtocolError("analysis slice identity or schema is invalid")
        seen.add(item["slice_id"])
        rule = item["rule"]
        kind, value = rule.get("kind"), rule.get("value")
        if kind in {"id_prefix", "not_id_prefix"}:
            valid = (set(rule) == {"kind", "value"} and isinstance(value, str)
                     and 0 < len(value) <= 32)
        elif kind in {"abs_x_le", "abs_x_gt"}:
            valid = (set(rule) == {"kind", "value"} and evaluator_id == "mse-v1"
                     and type(value) in (int, float) and math.isfinite(value) and value >= 0)
        else:
            valid = False
        if not valid:
            raise ProtocolError("analysis slice rule is invalid for this evaluator")
        normalized.append(item)
    return normalized


def _slice_rows(rows, rule):
    kind, value = rule["kind"], rule["value"]
    if kind == "id_prefix":
        selected = [row for row in rows if row["id"].startswith(value)]
    elif kind == "not_id_prefix":
        selected = [row for row in rows if not row["id"].startswith(value)]
    elif kind == "abs_x_le":
        selected = [row for row in rows if abs(row["x"]) <= value]
    elif kind == "abs_x_gt":
        selected = [row for row in rows if abs(row["x"]) > value]
    else:
        raise ProtocolError("unknown analysis slice rule")
    if not selected:
        raise ProtocolError("registered analysis slice selected no rows")
    return selected


def _slice_score(rows, predictions, evaluator_id, unit=None):
    ids = {row["id"] for row in rows}
    if isinstance(predictions, list):
        predictions = [item for item in predictions if item["id"] in ids]
    return score(rows, predictions, evaluator_id, unit=unit)


def _validate_points(points, seeds, spec, label):
    if (not isinstance(points, list) or len(points) != len(seeds)
            or any(not isinstance(point, dict) or set(point) != {"seed", "value"}
                   or type(point["seed"]) is not int for point in points)
            or [point["seed"] for point in points] != seeds):
        raise ProtocolError(f"{label} does not contain every preregistered seed")
    values = [point["value"] for point in points]
    for value in values:
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ProtocolError(f"{label} contains a non-finite score")
        # 值域来自指标契约本身，新指标不必再改这段校验代码。
        if not spec.accepts(value):
            raise ProtocolError(
                f"{label} score is outside the declared metric domain ({spec.range_text()})")
    return values


def _validate_response(response, request):
    expected = {"schema_version": request["schema_version"],
                "request_id": request["request_id"], "request_sha256": digest(request),
                "evaluator_id": request["evaluator_id"],
                "evaluator_hash": request["evaluator_hash"],
                "scoring_code_sha256": request["scoring_code_sha256"],
                "service_version": SERVICE_VERSION,
                "service_sha256": file_hash(Path(__file__)),
                "trust": "separate_process_same_account"}
    fields = set(expected) | {"per_seed", "mean", "std"}
    if request["schema_version"] == "3.0":
        fields.add("slices")
    if not isinstance(response, dict) or set(response) != fields:
        raise ProtocolError("evaluation response has missing or unknown fields")
    for name, value in expected.items():
        if response[name] != value:
            raise ProtocolError(f"evaluation response identity mismatch: {name}")
    spec = evaluator_metric(request["evaluator_id"])
    values = _validate_points(response["per_seed"], request["expected_seeds"],
                              spec, "global scores")
    if (type(response["mean"]) not in (int, float)
            or type(response["std"]) not in (int, float)
            or not math.isfinite(response["mean"]) or not math.isfinite(response["std"])
            or response["std"] < 0):
        raise ProtocolError("evaluation summary must be finite with nonnegative std")
    expected_stats = (statistics.mean(values),
                      statistics.stdev(values) if len(values) > 1 else 0.0)
    if (not math.isclose(response["mean"], expected_stats[0], rel_tol=1e-12, abs_tol=1e-12)
            or not math.isclose(response["std"], expected_stats[1], rel_tol=1e-12,
                                abs_tol=1e-12)):
        raise ProtocolError("evaluation global summary is inconsistent with per-seed scores")
    if request["schema_version"] == "3.0":
        registered = _analysis_slices(request["analysis_slices"], request["evaluator_id"])
        slices = response["slices"]
        if (not isinstance(slices, list) or len(slices) != len(registered)
                or [item.get("slice_id") for item in slices]
                != [item["slice_id"] for item in registered]):
            raise ProtocolError("evaluation response slices do not match registration")
        for item in slices:
            if (not isinstance(item, dict)
                    or set(item) != {"slice_id", "n", "per_seed", "mean", "std"}
                    or type(item["n"]) is not int or item["n"] < 1):
                raise ProtocolError("evaluation response slice schema is invalid")
            slice_values = _validate_points(item["per_seed"], request["expected_seeds"],
                                            spec, "slice scores")
            expected_slice = (statistics.mean(slice_values),
                              statistics.stdev(slice_values) if len(slice_values) > 1 else 0.0)
            if (type(item["mean"]) not in (int, float)
                    or type(item["std"]) not in (int, float)
                    or not math.isclose(item["mean"], expected_slice[0], rel_tol=1e-12,
                                        abs_tol=1e-12)
                    or not math.isclose(item["std"], expected_slice[1], rel_tol=1e-12,
                                        abs_tol=1e-12)):
                raise ProtocolError("evaluation slice summary is inconsistent")


def evaluate_request(request):
    required = {"schema_version", "request_id", "dataset", "dataset_sha256",
                "evaluator_id", "evaluator_hash", "predictions", "expected_seeds",
                "scoring_code_sha256"}
    if not isinstance(request, dict) or request.get("schema_version") not in {"2.0", "3.0"}:
        raise ProtocolError("evaluation request version is unsupported")
    if request["schema_version"] == "3.0":
        required.add("analysis_slices")
    if set(request) != required:
        raise ProtocolError("evaluation request has missing or unknown fields")
    _request_id(request["request_id"])
    predictions = _prediction_manifest(request["predictions"], request["expected_seeds"])
    if request["scoring_code_sha256"] != scoring_code_hash():
        raise ProtocolError("scoring implementation hash mismatch")
    evaluator_id = request["evaluator_id"]
    if evaluator_id not in EVALUATORS or digest(EVALUATORS[evaluator_id]) != request["evaluator_hash"]:
        raise ProtocolError("evaluator identity mismatch")
    data_path = Path(request["dataset"])
    if not data_path.is_file() or file_hash(data_path) != request["dataset_sha256"]:
        raise ProtocolError("evaluation dataset is missing or changed")
    rows = dataset(data_path, evaluator_id)
    slices = (_analysis_slices(request["analysis_slices"], evaluator_id)
              if request["schema_version"] == "3.0" else [])
    selected_rows = {item["slice_id"]: _slice_rows(rows, item["rule"]) for item in slices}
    points = []
    slice_points = {item["slice_id"]: [] for item in slices}
    for item in predictions:
        path = Path(item["path"])
        if not path.is_file() or file_hash(path) != item["sha256"]:
            raise ProtocolError("预测制品缺失或摘要变化")
        prediction_rows = read_json(path)
        points.append({"seed": item["seed"],
                       "value": score(rows, prediction_rows, evaluator_id,
                                      unit=item["seed"])})
        for registered in slices:
            slice_id = registered["slice_id"]
            slice_points[slice_id].append({
                "seed": item["seed"],
                "value": _slice_score(selected_rows[slice_id], prediction_rows, evaluator_id,
                                      unit=item["seed"]),
            })
    values = [point["value"] for point in points]
    response = {"schema_version": request["schema_version"],
                "request_id": request["request_id"], "request_sha256": digest(request),
                "evaluator_id": evaluator_id, "evaluator_hash": request["evaluator_hash"],
                "per_seed": points, "scoring_code_sha256": request["scoring_code_sha256"],
                "mean": statistics.mean(values),
                "std": statistics.stdev(values) if len(values) > 1 else 0.0,
                "service_version": SERVICE_VERSION,
                "service_sha256": file_hash(Path(__file__)),
                "trust": "separate_process_same_account"}
    if slices:
        response["slices"] = []
        for registered in slices:
            slice_id = registered["slice_id"]
            per_seed = slice_points[slice_id]
            raw = [point["value"] for point in per_seed]
            response["slices"].append({
                "slice_id": slice_id, "n": len(selected_rows[slice_id]), "per_seed": per_seed,
                "mean": statistics.mean(raw),
                "std": statistics.stdev(raw) if len(raw) > 1 else 0.0,
            })
    return response


def _validate_fold_id_list(ids, label):
    if (
        not isinstance(ids, list)
        or not ids
        or any(not isinstance(item, str) or not item for item in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ProtocolError(f"{label} must be a non-empty list of unique string IDs")
    return ids


def _equal_unit_group_mean(fold_rows, seed_aligned_preds, evaluator_id, groups):
    n_seeds = float(len(seed_aligned_preds))
    unit_errors = {}
    for row in fold_rows:
        unit = row_group_key(row, groups)
        avg_err = sum(
            row_error(row, aligned[row["id"]], evaluator_id)
            for aligned in seed_aligned_preds
        ) / n_seeds
        unit_errors.setdefault(unit, []).append(avg_err)
    if not unit_errors:
        raise ProtocolError("Cannot compute group_mean with zero analysis units")
    unit_means = [statistics.mean(unit_errors[unit]) for unit in sorted(unit_errors)]
    return float(statistics.mean(unit_means))


def _unit_se_stats(target_rows, seed_aligned_preds, evaluator_id, groups):
    n_seeds = float(len(seed_aligned_preds))
    unit_errors = {}
    for row in target_rows:
        unit = row_group_key(row, groups) if groups is not None else row["id"]
        avg_err = sum(
            row_error(row, aligned[row["id"]], evaluator_id)
            for aligned in seed_aligned_preds
        ) / n_seeds
        unit_errors.setdefault(unit, []).append(avg_err)
    if not unit_errors:
        raise ProtocolError("Cannot compute unit_se with zero analysis units")
    unit_means = [statistics.mean(unit_errors[unit]) for unit in sorted(unit_errors)]
    n_units = len(unit_means)
    unit_se = float(statistics.stdev(unit_means) / math.sqrt(n_units)) if n_units > 1 else 0.0
    return n_units, unit_se


def _score_fold_summary(fold_rows, predictions, seed_aligned_preds, evaluator_id, slices, groups):
    per_seed = []
    slice_points = {item["slice_id"]: [] for item in slices}
    selected_rows = {item["slice_id"]: _slice_rows(fold_rows, item["rule"]) for item in slices}
    for item, aligned in zip(predictions, seed_aligned_preds):
        pred_subset = [{"id": row["id"], "prediction": aligned[row["id"]]} for row in fold_rows]
        per_seed.append({
            "seed": item["seed"],
            "value": score(fold_rows, pred_subset, evaluator_id, unit=item["seed"]),
        })
        for registered in slices:
            sid = registered["slice_id"]
            s_rows = selected_rows[sid]
            s_preds = [{"id": row["id"], "prediction": aligned[row["id"]]} for row in s_rows]
            slice_points[sid].append({
                "seed": item["seed"],
                "value": score(s_rows, s_preds, evaluator_id, unit=item["seed"]),
            })
    values = [point["value"] for point in per_seed]
    fold_n_units, fold_unit_se = _unit_se_stats(
        fold_rows, seed_aligned_preds, evaluator_id, groups
    )
    summary = {
        "n": len(fold_rows),
        "n_units": fold_n_units,
        "unit_se": fold_unit_se,
        "per_seed": per_seed,
        "mean": statistics.mean(values),
        "std": statistics.stdev(values) if len(values) > 1 else 0.0,
        "slices": [],
    }
    if groups is not None:
        per_seed_group_mean = [
            {
                "seed": item["seed"],
                "value": _equal_unit_group_mean(fold_rows, [aligned], evaluator_id, groups),
            }
            for item, aligned in zip(predictions, seed_aligned_preds)
        ]
        summary["per_seed_group_mean"] = per_seed_group_mean
        summary["group_mean"] = statistics.mean(point["value"] for point in per_seed_group_mean)
    for registered in slices:
        sid = registered["slice_id"]
        s_per_seed = slice_points[sid]
        s_vals = [point["value"] for point in s_per_seed]
        s_n_units, s_unit_se = _unit_se_stats(
            selected_rows[sid], seed_aligned_preds, evaluator_id, groups
        )
        slice_entry = {
            "slice_id": sid,
            "n": len(selected_rows[sid]),
            "n_units": s_n_units,
            "unit_se": s_unit_se,
            "per_seed": s_per_seed,
            "mean": statistics.mean(s_vals),
            "std": statistics.stdev(s_vals) if len(s_vals) > 1 else 0.0,
        }
        if groups is not None:
            s_per_seed_gm = [
                {
                    "seed": item["seed"],
                    "value": _equal_unit_group_mean(
                        selected_rows[sid], [aligned], evaluator_id, groups
                    ),
                }
                for item, aligned in zip(predictions, seed_aligned_preds)
            ]
            slice_entry["per_seed_group_mean"] = s_per_seed_gm
            slice_entry["group_mean"] = statistics.mean(
                point["value"] for point in s_per_seed_gm
            )
        summary["slices"].append(slice_entry)
    return summary


def evaluate_dev_folds_request(request):
    """Evaluate disjoint dev_diag and dev_select folds in an isolated subprocess."""
    required = {
        "schema_version", "request_id", "dataset", "dataset_sha256",
        "evaluator_id", "evaluator_hash", "predictions", "expected_seeds",
        "scoring_code_sha256", "dev_diag_ids", "dev_select_ids", "split_policy",
    }
    optional = {"analysis_slices", "groups", "groups_sha256"}
    if not isinstance(request, dict) or request.get("schema_version") != DEV_FOLDS_SCHEMA:
        raise ProtocolError("dev_folds request schema_version is unsupported")
    keys = set(request)
    if not required <= keys or not keys <= (required | optional):
        raise ProtocolError("dev_folds request has missing or unknown fields")
    if ("groups" in request) != ("groups_sha256" in request):
        raise ProtocolError("groups and groups_sha256 must both be present or both absent")
    groups = None
    if "groups" in request:
        groups = request["groups"]
        if not isinstance(groups, dict) or not groups or digest(groups) != request["groups_sha256"]:
            raise ProtocolError("dev_folds request groups mapping or groups_sha256 is invalid")

    _request_id(request["request_id"])
    predictions = _prediction_manifest(request["predictions"], request["expected_seeds"])
    if request["scoring_code_sha256"] != scoring_code_hash():
        raise ProtocolError("scoring implementation hash mismatch")
    evaluator_id = request["evaluator_id"]
    if evaluator_id not in EVALUATORS or digest(EVALUATORS[evaluator_id]) != request["evaluator_hash"]:
        raise ProtocolError("evaluator identity mismatch")
    validate_dev_split_policy(request["split_policy"], evaluator_id=evaluator_id)

    data_path = assert_dev_path_safe(request["dataset"])
    if not data_path.is_file() or file_hash(data_path) != request["dataset_sha256"]:
        raise ProtocolError("evaluation dataset is missing or changed")
    rows = dataset(data_path, evaluator_id)

    diag_ids = _validate_fold_id_list(request["dev_diag_ids"], "dev_diag_ids")
    select_ids = _validate_fold_id_list(request["dev_select_ids"], "dev_select_ids")
    diag_set = set(diag_ids)
    select_set = set(select_ids)
    all_ids = {row["id"] for row in rows}
    if diag_set & select_set or (diag_set | select_set) != all_ids:
        raise ProtocolError("dev_diag_ids and dev_select_ids must be disjoint and exhaustive over dev rows")

    diag_rows = [row for row in rows if row["id"] in diag_set]
    select_rows = [row for row in rows if row["id"] in select_set]

    slices = (_normalize_fold_slices(request["analysis_slices"], evaluator_id)
              if "analysis_slices" in request else [])

    pack = evaluator_pack(evaluator_id)
    diag_aligned_per_seed = []
    select_aligned_per_seed = []
    for item in predictions:
        pred_path = assert_dev_path_safe(item["path"])
        if not pred_path.is_file() or file_hash(pred_path) != item["sha256"]:
            raise ProtocolError("预测制品缺失或摘要变化")
        pred_rows = read_json(pred_path)
        all_aligned = pack.validated_values(rows, pred_rows)
        diag_aligned_per_seed.append({rid: all_aligned[rid] for rid in diag_set})
        select_aligned_per_seed.append({rid: all_aligned[rid] for rid in select_set})

    diag_summary = _score_fold_summary(
        diag_rows, predictions, diag_aligned_per_seed, evaluator_id, slices, groups
    )
    select_summary = _score_fold_summary(
        select_rows, predictions, select_aligned_per_seed, evaluator_id, slices, groups
    )

    return {
        "schema_version": DEV_FOLDS_SCHEMA,
        "request_id": request["request_id"],
        "request_sha256": digest(request),
        "evaluator_id": evaluator_id,
        "evaluator_hash": request["evaluator_hash"],
        "scoring_code_sha256": request["scoring_code_sha256"],
        "service_version": SERVICE_VERSION,
        "service_sha256": file_hash(Path(__file__)),
        "trust": "separate_process_same_account",
        "dev_diag_ids": list(diag_ids),
        "dev_select_ids": list(select_ids),
        "dev_diag": diag_summary,
        "dev_select": select_summary,
    }


def _validate_unit_se_fields(entry, label):
    if "n_units" in entry:
        if type(entry["n_units"]) is not int or not (1 <= entry["n_units"] <= entry["n"]):
            raise ProtocolError(f"{label} n_units must be an int in [1, n]")
    if "unit_se" in entry:
        if (
            type(entry["unit_se"]) not in (int, float)
            or not math.isfinite(entry["unit_se"])
            or entry["unit_se"] < 0
        ):
            raise ProtocolError(f"{label} unit_se must be a finite non-negative number")


def _validate_dev_folds_response(response, request):
    expected = {
        "schema_version": DEV_FOLDS_SCHEMA,
        "request_id": request["request_id"],
        "request_sha256": digest(request),
        "evaluator_id": request["evaluator_id"],
        "evaluator_hash": request["evaluator_hash"],
        "scoring_code_sha256": request["scoring_code_sha256"],
        "service_version": SERVICE_VERSION,
        "service_sha256": file_hash(Path(__file__)),
        "trust": "separate_process_same_account",
    }
    fields = set(expected) | {"dev_diag_ids", "dev_select_ids", "dev_diag", "dev_select"}
    if not isinstance(response, dict) or set(response) != fields:
        raise ProtocolError("dev_folds response has missing or unknown fields")
    for name, value in expected.items():
        if response[name] != value:
            raise ProtocolError(f"dev_folds response identity mismatch: {name}")

    diag_ids = _validate_fold_id_list(response["dev_diag_ids"], "response.dev_diag_ids")
    select_ids = _validate_fold_id_list(response["dev_select_ids"], "response.dev_select_ids")
    if diag_ids != request["dev_diag_ids"] or select_ids != request["dev_select_ids"]:
        raise ProtocolError("dev_folds response fold IDs do not match request")
    if set(diag_ids) & set(select_ids):
        raise ProtocolError("dev_folds response folds must be disjoint")

    spec = evaluator_metric(request["evaluator_id"])
    has_groups = "groups" in request
    registered_slices = (_normalize_fold_slices(request["analysis_slices"], request["evaluator_id"])
                         if "analysis_slices" in request else [])
    fold_fields = (
        {"n", "per_seed", "mean", "std", "slices"}
        | ({"group_mean", "per_seed_group_mean"} if has_groups else set())
    )
    optional_unit_fields = {"n_units", "unit_se"}
    slice_fields = (
        {"slice_id", "n", "per_seed", "mean", "std"}
        | ({"group_mean", "per_seed_group_mean"} if has_groups else set())
    )

    for fold_name, expected_n in (("dev_diag", len(diag_ids)), ("dev_select", len(select_ids))):
        fold = response[fold_name]
        if (
            not isinstance(fold, dict)
            or not fold_fields <= set(fold)
            or not set(fold) <= (fold_fields | optional_unit_fields)
        ):
            raise ProtocolError(f"{fold_name} fold summary schema is invalid")
        if type(fold["n"]) is not int or fold["n"] != expected_n or fold["n"] < 1:
            raise ProtocolError(f"{fold_name} fold row count mismatch")
        _validate_unit_se_fields(fold, fold_name)
        values = _validate_points(
            fold["per_seed"], request["expected_seeds"], spec, f"{fold_name} scores"
        )
        if (
            type(fold["mean"]) not in (int, float)
            or type(fold["std"]) not in (int, float)
            or not math.isfinite(fold["mean"])
            or not math.isfinite(fold["std"])
            or fold["std"] < 0
        ):
            raise ProtocolError(f"{fold_name} summary must be finite with nonnegative std")
        expected_stats = (
            statistics.mean(values),
            statistics.stdev(values) if len(values) > 1 else 0.0,
        )
        if (
            not math.isclose(fold["mean"], expected_stats[0], rel_tol=1e-12, abs_tol=1e-12)
            or not math.isclose(fold["std"], expected_stats[1], rel_tol=1e-12, abs_tol=1e-12)
        ):
            raise ProtocolError(f"{fold_name} summary is inconsistent with per-seed scores")
        if has_groups:
            gm_values = _validate_points(
                fold["per_seed_group_mean"],
                request["expected_seeds"],
                spec,
                f"{fold_name} group_mean scores",
            )
            gm = fold["group_mean"]
            if (
                type(gm) not in (int, float)
                or not math.isfinite(gm)
                or gm < 0
                or not math.isclose(gm, statistics.mean(gm_values), rel_tol=1e-12, abs_tol=1e-12)
            ):
                raise ProtocolError(
                    f"{fold_name} group_mean is inconsistent with per_seed_group_mean"
                )

        slices = fold["slices"]
        if not isinstance(slices, list):
            raise ProtocolError(f"{fold_name} slices must be a list")
        if [item.get("slice_id") for item in slices if isinstance(item, dict)] != [
            item["slice_id"] for item in registered_slices
        ] or len(slices) != len(registered_slices):
            raise ProtocolError(f"{fold_name} slices do not match registration")
        for item in slices:
            if (
                not isinstance(item, dict)
                or not slice_fields <= set(item)
                or not set(item) <= (slice_fields | optional_unit_fields)
                or type(item["n"]) is not int
                or item["n"] < 1
            ):
                raise ProtocolError(f"{fold_name} slice schema is invalid")
            _validate_unit_se_fields(item, f"{fold_name} slice")
            s_values = _validate_points(
                item["per_seed"], request["expected_seeds"], spec, f"{fold_name} slice scores"
            )
            expected_slice = (
                statistics.mean(s_values),
                statistics.stdev(s_values) if len(s_values) > 1 else 0.0,
            )
            if (
                type(item["mean"]) not in (int, float)
                or type(item["std"]) not in (int, float)
                or not math.isfinite(item["mean"])
                or not math.isfinite(item["std"])
                or item["std"] < 0
                or not math.isclose(item["mean"], expected_slice[0], rel_tol=1e-12, abs_tol=1e-12)
                or not math.isclose(item["std"], expected_slice[1], rel_tol=1e-12, abs_tol=1e-12)
            ):
                raise ProtocolError(f"{fold_name} slice summary is inconsistent")
            if has_groups:
                sgm_values = _validate_points(
                    item["per_seed_group_mean"],
                    request["expected_seeds"],
                    spec,
                    f"{fold_name} slice group_mean scores",
                )
                sgm = item["group_mean"]
                if (
                    type(sgm) not in (int, float)
                    or not math.isfinite(sgm)
                    or sgm < 0
                    or not math.isclose(
                        sgm, statistics.mean(sgm_values), rel_tol=1e-12, abs_tol=1e-12
                    )
                ):
                    raise ProtocolError(
                        f"{fold_name} slice group_mean is inconsistent with per_seed_group_mean"
                    )


class IndependentEvaluator:
    def __init__(self, project, output_dir):
        self.project = Path(project).resolve()
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def score_core_result(self, state, result):
        _request_id(result["run_id"])
        run_dir = self.project / ".popper" / "runs" / result["run_id"]
        invocation = evaluator_pack(state["evaluator_id"]).invocation()
        predictions = [{"seed": point["seed"],
                        "path": str(run_dir / invocation.prediction_name(point["seed"])),
                        "sha256": file_hash(run_dir / invocation.prediction_name(point["seed"]))}
                       for point in result["per_seed"]]
        return self.score_artifacts(state, result["split"], result["run_id"], predictions)

    def score_artifacts(self, state, split, request_id, predictions):
        _request_id(request_id)
        if split not in {"dev", "test"}:
            raise ProtocolError("independent evaluator only accepts dev/test")
        data_path = (self.project / state["spec"][split]).resolve()
        expected_hash = state["input_hashes"][state["spec"][split]]
        if not data_path.is_relative_to(self.project) or file_hash(data_path) != expected_hash:
            raise ProtocolError("evaluation dataset differs from preregistration")
        rows = dataset(data_path, state["evaluator_id"])
        expected_units = repeat_values(
            evaluator_pack(state["evaluator_id"]), rows, state["spec"])
        predictions = _prediction_manifest(predictions, expected_units)
        for item in predictions:
            if not Path(item["path"]).is_file() or file_hash(item["path"]) != item["sha256"]:
                raise ProtocolError("预测制品缺失或摘要变化")
        slices = (state["spec"].get("analysis_slices", [])
                  if split in state['spec'].get('analysis_slice_splits',['dev','test']) else [])
        request = {"schema_version": "3.0" if slices else "2.0", "request_id": request_id,
                   "dataset": str(data_path), "dataset_sha256": expected_hash,
                   "evaluator_id": state["evaluator_id"],
                   "evaluator_hash": state["evaluator_hash"],
                   # v2/v3 wire name remains expected_seeds for compatibility; values are
                   # domain repeat units and may be analysis-unit IDs.
                   "predictions": predictions, "expected_seeds": expected_units,
                   "scoring_code_sha256": scoring_code_hash()}
        if slices:
            request["analysis_slices"] = slices
        target = self.output_dir / request_id
        target.mkdir(parents=True, exist_ok=True)
        request_path, response_path = target / "request.json", target / "response.json"
        if request_path.exists() and read_json(request_path) != request:
            raise ProtocolError("request_id cannot overwrite a different evaluation")
        if response_path.exists():
            if not request_path.is_file():
                raise ProtocolError("evaluation response lacks its source request")
            response = read_json(response_path)
            _validate_response(response, request)
            response["artifact_id"] = str(response_path)
            response["artifact_sha256"] = file_hash(response_path)
            return response
        try:
            with request_path.open("x", encoding="utf-8") as stream:
                stream.write(canonical(request))
        except FileExistsError:
            if read_json(request_path) != request:
                raise ProtocolError("request_id cannot overwrite a different evaluation")
        completed = subprocess.run(
            [sys.executable, "-c",
             "from popper.research.evaluation_service import main; raise SystemExit(main())",
             "--request", str(request_path), "--response", str(response_path)],
            cwd=str(Path(__file__).resolve().parents[2]), capture_output=True,
            text=True, timeout=120, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if completed.returncode != 0:
            raise ProtocolError(f"independent evaluator failed: {completed.stderr[-500:]}")
        response = read_json(response_path)
        _validate_response(response, request)
        response["artifact_id"] = str(response_path)
        response["artifact_sha256"] = file_hash(response_path)
        return response

    def score_dev_folds(self, state, run_id, predictions, split_policy, *, split="dev", groups=None):
        """Score disjoint dev_diag and dev_select folds via an isolated subprocess."""
        _request_id(run_id)
        assert_dev_split_scope(split=split)
        spec = state["spec"]
        evaluator_id = state["evaluator_id"]
        pack = evaluator_pack(evaluator_id)
        metadata = spec.get("metadata") if isinstance(spec, dict) else None
        planning_protocol = (
            metadata.get("planning_protocol")
            if isinstance(metadata, dict) and "planning_protocol" in metadata
            else None
        )
        normalized_policy = validate_dev_split_policy(
            split_policy,
            planning_protocol=planning_protocol,
            evaluator_id=evaluator_id,
            units_from_data=getattr(pack, "units_from_data", False),
        )
        data_path = assert_dev_path_safe(
            self.project / spec[split],
            project=self.project,
            spec=spec,
            run_dir=self.output_dir.parent,
            split=split,
        )
        expected_hash = state["input_hashes"][spec[split]]
        if not data_path.is_relative_to(self.project) or file_hash(data_path) != expected_hash:
            raise ProtocolError("evaluation dataset differs from preregistration")
        rows = dataset(data_path, evaluator_id)
        expected_units = repeat_values(pack, rows, spec)
        predictions = _prediction_manifest(predictions, expected_units)
        for item in predictions:
            assert_dev_path_safe(
                item["path"],
                project=self.project,
                spec=spec,
                run_dir=None,
                split=split,
            )
            if not Path(item["path"]).is_file() or file_hash(item["path"]) != item["sha256"]:
                raise ProtocolError("预测制品缺失或摘要变化")

        slice_splits = spec.get("analysis_slice_splits", ["dev", "test"])
        slices = spec.get("analysis_slices", []) if "dev" in slice_splits else []
        partition = partition_dev_rows(
            rows,
            evaluator_id,
            normalized_policy,
            groups=groups,
            analysis_slices=slices,
            analysis_slice_splits=slice_splits,
        )

        request = {
            "schema_version": DEV_FOLDS_SCHEMA,
            "request_id": run_id,
            "dataset": str(data_path),
            "dataset_sha256": expected_hash,
            "evaluator_id": evaluator_id,
            "evaluator_hash": state["evaluator_hash"],
            "predictions": predictions,
            "expected_seeds": expected_units,
            "scoring_code_sha256": scoring_code_hash(),
            "dev_diag_ids": partition["dev_diag_ids"],
            "dev_select_ids": partition["dev_select_ids"],
            "split_policy": normalized_policy,
        }
        if slices:
            request["analysis_slices"] = slices
        if groups is not None:
            request["groups"] = groups
            request["groups_sha256"] = digest(groups)

        target = self.output_dir / run_id
        target.mkdir(parents=True, exist_ok=True)
        request_path = assert_dev_path_safe(
            target / "dev_folds.request.json",
            project=self.project,
            spec=spec,
            run_dir=self.output_dir.parent,
            split=split,
        )
        response_path = assert_dev_path_safe(
            target / "dev_folds.json",
            project=self.project,
            spec=spec,
            run_dir=self.output_dir.parent,
            split=split,
        )
        if request_path.exists() and read_json(request_path) != request:
            raise ProtocolError("request_id cannot overwrite a different dev_folds evaluation")
        if response_path.exists():
            if not request_path.is_file():
                raise ProtocolError("dev_folds response lacks its source request")
            response = read_json(response_path)
            _validate_dev_folds_response(response, request)
            return {
                **response,
                "artifact_id": str(response_path),
                "artifact_sha256": file_hash(response_path),
            }
        try:
            with request_path.open("x", encoding="utf-8") as stream:
                stream.write(canonical(request))
        except FileExistsError:
            if read_json(request_path) != request:
                raise ProtocolError("request_id cannot overwrite a different dev_folds evaluation")
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "from popper.research.evaluation_service import main; raise SystemExit(main())",
                "--folds-request",
                str(request_path),
                "--folds-response",
                str(response_path),
            ],
            cwd=str(Path(__file__).resolve().parents[2]),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode != 0:
            raise ProtocolError(f"independent dev_folds evaluator failed: {completed.stderr[-500:]}")
        response = read_json(response_path)
        _validate_dev_folds_response(response, request)
        return {
            **response,
            "artifact_id": str(response_path),
            "artifact_sha256": file_hash(response_path),
        }


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", type=Path)
    parser.add_argument("--response", type=Path)
    parser.add_argument("--folds-request", type=Path)
    parser.add_argument("--folds-response", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.request is not None or args.response is not None:
            if (
                args.request is None
                or args.response is None
                or args.folds_request is not None
                or args.folds_response is not None
            ):
                raise ProtocolError(
                    "must specify either (--request, --response) or (--folds-request, --folds-response)"
                )
            write_json(args.response, evaluate_request(read_json(args.request)))
            return 0
        if args.folds_request is not None or args.folds_response is not None:
            if args.folds_request is None or args.folds_response is None:
                raise ProtocolError("both --folds-request and --folds-response are required")
            assert_dev_path_safe(args.folds_request)
            assert_dev_path_safe(args.folds_response)
            write_json(args.folds_response, evaluate_dev_folds_request(read_json(args.folds_request)))
            return 0
        raise ProtocolError("missing --request/--response or --folds-request/--folds-response")
    except (ProtocolError, OSError, ValueError, KeyError, TypeError) as error:
        print(f"evaluation_service: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
