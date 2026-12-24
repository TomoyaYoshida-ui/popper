"""Open independent-unit comparison without model-family AST/config locks.

Supports research-runtime/v3 projects where generated hypothesis code revisions
evolve freely within synthesis_policy while preserving paired-unit bootstrap CIs,
seed alignment, and deterministic offline replay verification.
"""
from __future__ import annotations

import argparse
import math
import subprocess
import sys
from pathlib import Path

from ..core import ProtocolError, digest, file_hash, read_json, write_json
from .diagnostics import row_group_key

SCHEMA = "open-unit-ci/v1"


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _validate_prediction_predicate(prediction, label):
    if not isinstance(prediction, dict) or set(prediction) != {"operator", "threshold"}:
        raise ProtocolError(f"{label} prediction predicate is invalid")
    op, threshold = prediction["operator"], prediction["threshold"]
    if (
        op not in {"gt", "gte", "lt", "between"}
        or (op != "between" and not _finite(threshold))
        or (
            op == "between"
            and (
                not isinstance(threshold, list)
                or len(threshold) != 2
                or not all(_finite(v) for v in threshold)
                or threshold[0] >= threshold[1]
            )
        )
    ):
        raise ProtocolError(f"{label} prediction threshold is invalid")


def validate_protocol(protocol):
    required = {
        "schema",
        "metric",
        "effect",
        "aggregation",
        "unit",
        "confidence",
        "bootstrap_samples",
        "bootstrap_seed",
        "minimum_units",
        "model_seed",
        "groups",
        "primary_dev_prefix",
        "confirmation_policy",
        "default_prediction",
    }
    if not isinstance(protocol, dict) or not required <= protocol.keys() or protocol["schema"] != SCHEMA:
        raise ProtocolError("Open independent-unit comparison protocol is incomplete or unsupported")
    p = protocol
    metric = p["metric"]
    if not isinstance(metric, dict) or metric not in (
        {"name": "mae", "direction": "min"},
        {"name": "mse", "direction": "min"},
    ):
        raise ProtocolError("Open independent-unit comparison supports registered MAE/MSE minimization")
    name = metric["name"]
    if (
        p["effect"] != "relative_" + name + "_improvement"
        or p["aggregation"] != "equal_analysis_unit_mean_" + name
        or p["unit"] != "ratio"
        or p["confidence"] != 0.95
        or p["bootstrap_samples"] != 10000
        or type(p["bootstrap_seed"]) is not int
        or not 0 <= p["bootstrap_seed"] < 2**64
        or type(p["minimum_units"]) is not int
        or p["minimum_units"] < 2
        or type(p["model_seed"]) is not int
    ):
        raise ProtocolError("Unsupported frozen statistics in open-unit-ci/v1 protocol")
    if "model_seeds" in p:
        seeds = p["model_seeds"]
        if (
            not isinstance(seeds, list)
            or not seeds
            or any(type(s) is not int for s in seeds)
            or len(set(seeds)) != len(seeds)
            or p["model_seed"] not in seeds
        ):
            raise ProtocolError("open-unit-ci/v1 model_seeds must be a unique non-empty int list containing model_seed")
    if (
        not isinstance(p["groups"], dict)
        or not p["groups"]
        or any(
            not isinstance(k, str)
            or not k
            or not isinstance(v, (str, int))
            or type(v) is bool
            or str(v) == ""
            for k, v in p["groups"].items()
        )
    ):
        raise ProtocolError("Independent analysis units require a non-empty frozen groups mapping")
    if "analysis_unit" in p:
        unit = p["analysis_unit"]
        if (
            not isinstance(unit, dict)
            or not isinstance(unit.get("kind"), str)
            or not unit["kind"].strip()
            or unit["kind"] == "train_seed"
            or not isinstance(unit.get("definition"), str)
            or not unit["definition"].strip()
            or unit.get("training_seeds_are_analysis_units") is True
        ):
            raise ProtocolError("open-unit-ci/v1 analysis_unit must declare an independent unit, not train_seed")
    if "scope_schema" in p:
        if not isinstance(p["scope_schema"], list) or not p["scope_schema"]:
            raise ProtocolError("open-unit-ci/v1 scope_schema must be a non-empty list when declared")
    policy = p["confirmation_policy"]
    if (
        not isinstance(policy, dict)
        or policy.get("schema") != "selected_by_registered_dev_metric/v1"
        or policy.get("direction") != metric["direction"]
        or policy.get("tie_break") != "hypothesis_id"
        or not isinstance(policy.get("selection_metric"), str)
        or not policy["selection_metric"].strip()
    ):
        raise ProtocolError("open-unit-ci/v1 confirmation_policy is invalid")
    _validate_prediction_predicate(p["default_prediction"], "default_prediction")
    if "hypothesis_predictions" in p:
        hp = p["hypothesis_predictions"]
        if not isinstance(hp, dict):
            raise ProtocolError("open-unit-ci/v1 hypothesis_predictions must be a dict")
        for hid, pred in hp.items():
            if not isinstance(hid, str) or not hid:
                raise ProtocolError("open-unit-ci/v1 hypothesis_predictions keys must be non-empty strings")
            _validate_prediction_predicate(pred, f"hypothesis_predictions[{hid}]")
    if "hypothesis_contrasts" in p:
        hc = p["hypothesis_contrasts"]
        hp = p.get("hypothesis_predictions") or {}
        if not isinstance(hc, dict):
            raise ProtocolError("open-unit-ci/v1 hypothesis_contrasts must be a dict")
        seen_alts = set()
        for hid, contrast in hc.items():
            alt = contrast.get("alternative_id") if isinstance(contrast, dict) else None
            if (
                not isinstance(hid, str)
                or not hid
                or not isinstance(alt, str)
                or not alt
                or alt in seen_alts
                or alt not in hp
            ):
                raise ProtocolError("open-unit-ci/v1 hypothesis_contrasts entry is invalid")
            seen_alts.add(alt)
    scopes = p.get("analysis_scopes", {})
    if (
        not isinstance(scopes, dict)
        or any(
            not isinstance(k, str)
            or not k.startswith("dev:slice:")
            or not isinstance(v, str)
            or not v
            for k, v in scopes.items()
        )
        or len(set(scopes.values())) != len(scopes)
        or not isinstance(p["primary_dev_prefix"], str)
        or (p["primary_dev_prefix"] and p["primary_dev_prefix"] not in scopes.values())
    ):
        raise ProtocolError("Frozen development scope mapping is invalid")
    return protocol


def _identity(observation):
    return {key: value for key, value in observation.items() if key != "status"}


def _prediction_rows(observation, protocol, expected_seeds):
    from .evaluation_service import evaluate_request

    artifact = Path(observation["artifact_id"])
    if file_hash(artifact) != observation["artifact_sha256"]:
        raise ProtocolError("Independent evaluation artifact changed")
    request = read_json(artifact.parent / "request.json")
    response = read_json(artifact)
    if (
        request["evaluator_id"] != protocol["metric"]["name"] + "-v1"
        or observation["scorer_id"] != request["evaluator_id"]
        or observation["unit"] != protocol["metric"]["name"]
        or request["expected_seeds"] != expected_seeds
        or response != evaluate_request(request)
        or response["service_sha256"] != observation["evaluator_service_hash"]
    ):
        raise ProtocolError("Independent evaluation cannot be reproduced with frozen metric and seeds")
    scope = observation["scope"]
    selector = "mean"
    if scope.startswith("dev:slice:"):
        sid = scope.removeprefix("dev:slice:")
        matches = [
            (i, registered)
            for i, registered in enumerate(request.get("analysis_slices", []))
            if registered["slice_id"] == sid
        ]
        if len(matches) != 1 or matches[0][1]["rule"] != {
            "kind": "id_prefix",
            "value": protocol.get("analysis_scopes", {}).get(scope),
        }:
            raise ProtocolError("Observation scope does not bind the frozen evaluator slice")
        selector = "slices." + str(matches[0][0]) + ".mean"
    elif scope not in {"dev", "confirmation"}:
        raise ProtocolError("Unknown independently evaluated observation scope")
    if observation["selector"] != selector:
        raise ProtocolError("Observation selector contradicts its registered scope")
    selected = response
    try:
        for part in observation["selector"].split("."):
            selected = selected[int(part)] if isinstance(selected, list) else selected[part]
    except (ValueError, KeyError, IndexError, TypeError):
        raise ProtocolError("Observation selector cannot be independently reproduced") from None
    if selected != observation["value"]:
        raise ProtocolError("Observation value differs from independently reproduced evaluator")

    data_path = Path(request["dataset"])
    if file_hash(data_path) != request["dataset_sha256"]:
        raise ProtocolError("Frozen evaluation dataset changed")
    rows = read_json(data_path)
    row_ids = {row["id"] for row in rows}
    per_seed_values = []
    for entry in request["predictions"]:
        pred_path = Path(entry["path"])
        if file_hash(pred_path) != entry["sha256"]:
            raise ProtocolError("Prediction artifact hash mismatch")
        predicted = read_json(pred_path)
        values = {}
        for row in predicted:
            if (
                not isinstance(row, dict)
                or set(row) != {"id", "prediction"}
                or not isinstance(row["id"], str)
                or row["id"] in values
                or not _finite(row["prediction"])
            ):
                raise ProtocolError("Open prediction coverage or value is invalid")
            values[row["id"]] = float(row["prediction"])
        if set(values) != row_ids:
            raise ProtocolError("Open predictions must cover every evaluated row once")
        per_seed_values.append(values)
    return rows, per_seed_values, request["dataset_sha256"]


def paired_statistics(baseline, candidate, seed, *, minimum_units=30):
    import numpy as np

    a, b = np.asarray(baseline, dtype=float), np.asarray(candidate, dtype=float)
    if (
        a.ndim != 1
        or a.shape != b.shape
        or not len(a)
        or not np.isfinite(a).all()
        or not np.isfinite(b).all()
        or np.any(a < 0)
        or np.any(b < 0)
    ):
        raise ProtocolError("Independent-unit errors are invalid")
    if a.mean() <= 1e-12:
        raise ProtocolError("Relative improvement baseline denominator is zero")
    indices = np.random.default_rng(seed).integers(0, len(a), size=(10000, len(a)))
    aa, bb = a[indices].mean(axis=1), b[indices].mean(axis=1)
    if np.any(aa <= 1e-12):
        raise ProtocolError("Bootstrap relative-improvement denominator is zero")
    return {
        "mean_effect": float((a.mean() - b.mean()) / a.mean()),
        "ci95": np.quantile((aa - bb) / aa, [0.025, 0.975]).tolist(),
        "quality": "valid" if len(a) >= minimum_units else "insufficient",
        "n_units": len(a),
        "baseline_value": float(a.mean()),
        "candidate_value": float(b.mean()),
    }


def evaluate(packet):
    import numpy as np

    protocol_path = Path(packet["protocol_path"])
    if file_hash(protocol_path) != packet["protocol_sha256"]:
        raise ProtocolError("Frozen comparison protocol changed")
    protocol = validate_protocol(read_json(protocol_path))
    observations = packet["observations"]
    if len(observations) != 2 or observations[0]["scope"] != observations[1]["scope"]:
        raise ProtocolError("Comparison requires paired observations in one registered scope")
    expected_seeds = list(
        packet.get("expected_seeds")
        or protocol.get("model_seeds")
        or [protocol["model_seed"]]
    )
    decoded = [_prediction_rows(obs, protocol, expected_seeds) for obs in observations]
    if decoded[0][2] != decoded[1][2]:
        raise ProtocolError("Comparison requires identical frozen evaluation data")

    scope = observations[1]["scope"]
    if scope == "dev":
        if protocol["primary_dev_prefix"]:
            raise ProtocolError("Whole development split is not a registered comparison scope")
        prefix = ""
    elif scope.startswith("dev:slice:"):
        if scope not in protocol.get("analysis_scopes", {}):
            raise ProtocolError("Unknown frozen comparison scope")
        prefix = protocol["analysis_scopes"][scope]
    elif scope == "confirmation":
        prefix = ""
    else:
        raise ProtocolError("Unknown frozen comparison split")

    name = protocol["metric"]["name"]
    grouped = []
    for rows, seed_values_list, _ in decoded:
        errors = {}
        n_seeds = float(len(seed_values_list))
        for row in rows:
            if prefix and not row["id"].startswith(prefix):
                continue
            unit = row_group_key(row, protocol["groups"])
            row_err = 0.0
            for values in seed_values_list:
                err = abs(values[row["id"]] - row["y"])
                row_err += err**2 if name == "mse" else err
            errors.setdefault(unit, []).append(row_err / n_seeds)
        grouped.append({unit: float(np.mean(vals)) for unit, vals in errors.items()})
    if not grouped[0] or set(grouped[0]) != set(grouped[1]):
        raise ProtocolError("Independent analysis units do not pair across baseline and candidate")

    units = sorted(grouped[0])
    stats = paired_statistics(
        [grouped[0][u] for u in units],
        [grouped[1][u] for u in units],
        protocol["bootstrap_seed"],
        minimum_units=protocol["minimum_units"],
    )
    baseline_value, candidate_value = stats.pop("baseline_value"), stats.pop("candidate_value")

    candidate = observations[1]["hypothesis_id"]
    hp_map = protocol.get("hypothesis_predictions") or {}
    out_hp = {candidate: hp_map.get(candidate, protocol["default_prediction"])}
    contrasts = protocol.get("hypothesis_contrasts") or {}
    if candidate in contrasts:
        alt_id = contrasts[candidate]["alternative_id"]
        out_hp[alt_id] = hp_map.get(alt_id, protocol["default_prediction"])

    return {
        "schema": SCHEMA,
        "request_sha256": digest(packet),
        "service_sha256": file_hash(Path(__file__)),
        "metric": protocol["effect"],
        "unit": protocol["unit"],
        "aggregation": protocol["aggregation"],
        **stats,
        "baseline_" + name: baseline_value,
        "candidate_" + name: candidate_value,
        "baseline_group_" + name: baseline_value,
        "candidate_group_" + name: candidate_value,
        "analysis_prefix": prefix,
        "hypothesis_predictions": out_hp,
        "model_seeds": expected_seeds,
        "mechanism_proven": False,
        "trust": "separate_process_same_account",
    }


def verify_artifact(descriptor, observations):
    request, response = Path(descriptor["request"]), Path(descriptor["response"])
    if file_hash(request) != descriptor["request_sha256"] or file_hash(response) != descriptor["response_sha256"]:
        raise ProtocolError("Independent comparison artifact changed")
    packet = read_json(request)
    if packet["observations"] != [_identity(o) for o in observations]:
        raise ProtocolError("Independent comparison references different observations")
    result = read_json(response)
    if evaluate(packet) != result:
        raise ProtocolError("Open independent-unit comparison cannot be reproduced")
    return result


def compare_observations(project, run_dir, baseline, candidate):
    project_path = Path(project)
    source = project_path / "judgment-protocol.json"
    spec_path = project_path / "experiment.json"
    expected_seeds = None
    if spec_path.is_file():
        spec = read_json(spec_path)
        if isinstance(spec.get("seeds"), list) and spec["seeds"]:
            expected_seeds = list(spec["seeds"])
    packet = {
        "protocol_path": str(source),
        "protocol_sha256": file_hash(source),
        "observations": [_identity(o) for o in (baseline, candidate)],
    }
    if expected_seeds is not None:
        packet["expected_seeds"] = expected_seeds
    root = Path(run_dir) / "comparisons" / digest(packet)[:24]
    root.mkdir(parents=True, exist_ok=True)
    request, response = root / "request.json", root / "response.json"
    if request.exists() and read_json(request) != packet:
        raise ProtocolError("Comparison request identity conflict")
    if not request.exists():
        write_json(request, packet)
    if not response.exists():
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "popper.research.open_comparison",
                "--request",
                str(request),
                "--response",
                str(response),
            ],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode:
            write_json(
                root / "failure.json",
                {"returncode": result.returncode, "error_type": "comparison_process_failed"},
            )
            raise ProtocolError("Open independent-unit comparison process failed")
    descriptor = {
        "comparison_schema": SCHEMA,
        "request": str(request),
        "response": str(response),
        "request_sha256": file_hash(request),
        "response_sha256": file_hash(response),
    }
    verify_artifact(descriptor, (baseline, candidate))
    return descriptor


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--response", required=True, type=Path)
    args = parser.parse_args()
    write_json(args.response, evaluate(read_json(args.request)))
