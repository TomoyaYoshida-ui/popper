"""Leak-free residual/error-attribution diagnostics (DIAG-*) and dev_diag/dev_select split."""
from __future__ import annotations

import hashlib
import math
import os
import re
import statistics
import time
import uuid
from pathlib import Path

from ..core import (
    ProtocolError,
    canonical,
    dataset,
    digest,
    evaluator_metric,
    evaluator_pack,
    file_hash,
    is_safe_relative,
    portable_path,
    read_json,
    resolve_evaluator,
)
from ..domains.protocol import ALIGNED_PREDICTION
from .runtime_facade import REGISTERED_PLANNING_PROTOCOLS

DIAG_SCHEMA = "research-diagnostics/v1"
DIAG_CONTEXT_SCHEMA = "research-diagnostics-context/v1"
DEV_SPLIT_SCHEMA = "dev-diag-select/v1"

DIAG_MAX_BYTES = 8192
DIAG_CONTEXT_MAX_BYTES = 16384
DIAG_CONTEXT_MAX_ENTRIES = 8

WORST_SUBGROUPS_CAP = 8
SLICE_COMPARISON_CAP = 16
FEATURE_SIGNALS_CAP = 16

_REPARSE_ATTRIBUTE = 0x400
_DIAG_ID_RE = re.compile(r"^DIAG-[0-9a-f]{16}$")
_SLICE_ID_RE = re.compile(r"^s[0-9]{1,2}$")

_FORBIDDEN_FILENAMES = frozenset({
    "test.json",
    "oracle-private.json",
    "holdout-seal.json",
    "holdout.sqlite",
})

_FORBIDDEN_JSON_KEYS = frozenset({
    "holdout_rows",
    "holdout_labels",
    "holdout_ids",
    "oracle",
    "oracle_private",
    "test_labels",
    "hidden_truth",
    "ground_truth",
    "generator",
    "popper_api_key",
    "api_key",
    "password",
    "secret",
})

_REDACTED_TEXT_TOKENS = frozenset({
    "holdout_rows",
    "holdout_labels",
    "holdout_ids",
    "oracle_private",
    "test_labels",
    "hidden_truth",
    "ground_truth",
    "popper_api_key",
    "oracle-private.json",
    "holdout-seal.json",
    "holdout.sqlite",
})

_LABEL_DOMAINS = frozenset({
    "binary-accuracy-v1",
    "binary-f1-v1",
    "multiclass-macro-f1-v1",
    "mlebench-spooky-logloss-v1",
    "mlebench-pizza-auc-v1",
})

_WIN_ABS_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'`,;)\]]*")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'`,;)\]]+")
_UNIX_ABS_PATH_RE = re.compile(r"(?:(?<=^)|(?<=[\s(\[\"'=:,]))/[A-Za-z0-9._-]+(?:/[^\s\"'`,;)\]]*)*")
_ABS_VALUE_START_RE = re.compile(r"(?:[A-Za-z]:[\\/]|^\\\\|^/)")


def _finite_number(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attrs & _REPARSE_ATTRIBUTE)


def _check_plain_ancestors(path: Path) -> None:
    for item in (path, *path.parents):
        if _is_reparse_or_symlink(item):
            raise ProtocolError(f"Symlink or reparse point is forbidden: {item.name}")


def assert_dev_split_scope(*, split=None, scope=None) -> None:
    """Reject any test/confirmation split or scope before touching files or metrics."""
    if split is not None:
        if not isinstance(split, str) or split not in {"dev", "dev_diag", "dev_select"}:
            raise ProtocolError(f"Diagnostics and dev folds only allow dev split, got {split!r}")
    if scope is not None:
        if (
            not isinstance(scope, str)
            or scope == "test"
            or scope.startswith("test:")
            or scope.startswith("confirmation")
        ):
            raise ProtocolError(f"Diagnostics and dev folds forbid confirmation/test scope: {scope!r}")


def _safe_resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError as exc:
        raise ProtocolError(f"Failed to resolve diagnostic/fold path {path.name!r}: {exc}") from exc


def assert_dev_path_safe(
    path: Path | str,
    *,
    project: Path | str | None = None,
    spec: dict | None = None,
    run_dir: Path | str | None = None,
    split: str | None = None,
    scope: str | None = None,
) -> Path:
    """Fail closed on holdout/test paths, forbidden filenames, symlinks, or reparse points."""
    assert_dev_split_scope(split=split, scope=scope)
    if path is None or (isinstance(path, str) and not path.strip()):
        raise ProtocolError("Diagnostic/fold path must be non-empty")
    raw_str = str(path)
    if raw_str.startswith(("\\\\", "//")):
        raise ProtocolError(f"UNC/network path is forbidden in diagnostics/folds: {raw_str!r}")
    if ".." in Path(raw_str.replace("\\", "/")).parts:
        raise ProtocolError("Diagnostic/fold path cannot contain '..' traversal")
    raw = Path(path)
    project_path = Path(project) if project is not None else None
    run_dir_path = Path(run_dir) if run_dir is not None else None
    used_relative = False

    if project_path is not None:
        _check_plain_ancestors(project_path)
        if is_safe_relative(raw_str):
            raw = project_path / portable_path(raw_str)
            used_relative = True
        elif not re.match(r"^(?:[A-Za-z]:[\\/]|/)", raw_str):
            raise ProtocolError(f"Relative diagnostic/fold path must be normalized: {raw_str!r}")
    if run_dir_path is not None:
        _check_plain_ancestors(run_dir_path)

    _check_plain_ancestors(raw)

    if raw.name.casefold() in _FORBIDDEN_FILENAMES:
        raise ProtocolError(f"Holdout/test file access is forbidden in diagnostics/folds: {raw.name}")

    resolved = _safe_resolve(raw)
    if resolved.name.casefold() in _FORBIDDEN_FILENAMES:
        raise ProtocolError(
            f"Resolved holdout/test file access is forbidden in diagnostics/folds: {resolved.name}"
        )

    proj_resolved = _safe_resolve(project_path) if project_path is not None else None
    run_resolved = _safe_resolve(run_dir_path) if run_dir_path is not None else None

    if proj_resolved is not None and run_resolved is not None:
        if not (resolved.is_relative_to(proj_resolved) or resolved.is_relative_to(run_resolved)):
            raise ProtocolError(f"Diagnostic/fold path escapes project and run_dir: {raw_str!r}")
    elif proj_resolved is not None and used_relative:
        if not resolved.is_relative_to(proj_resolved):
            raise ProtocolError(f"Relative diagnostic/fold path escapes project: {raw_str!r}")

    if isinstance(spec, dict) and proj_resolved is not None:
        for forbidden_key in ("test", "confirmation_train"):
            rel = spec.get(forbidden_key)
            if isinstance(rel, str) and rel.strip():
                forbidden_target = _safe_resolve(proj_resolved / rel)
                if resolved == forbidden_target:
                    raise ProtocolError(
                        f"Diagnostics/folds cannot access spec[{forbidden_key!r}]"
                    )
    elif isinstance(spec, dict):
        for forbidden_key in ("test", "confirmation_train"):
            rel = spec.get(forbidden_key)
            if isinstance(rel, str) and rel.strip() and Path(rel).name.casefold() == resolved.name.casefold():
                if resolved.name.casefold() in _FORBIDDEN_FILENAMES:
                    raise ProtocolError(
                        f"Diagnostics/folds cannot access spec[{forbidden_key!r}]"
                    )

    return resolved


def sanitize_diagnostic_text(text, *, max_chars: int = 240) -> str:
    """Redact host absolute paths and sensitive tokens, normalize whitespace, and bound length."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    cleaned = _WIN_ABS_PATH_RE.sub("<path>", text)
    cleaned = _UNC_PATH_RE.sub("<path>", cleaned)
    cleaned = _UNIX_ABS_PATH_RE.sub("<path>", cleaned)
    for token in _REDACTED_TEXT_TOKENS:
        cleaned = re.sub(re.escape(token), "<redacted>", cleaned, flags=re.IGNORECASE)
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_chars]


def _assert_no_forbidden_keys_or_paths(obj, *, allow_keys: bool = True) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if allow_keys and isinstance(key, str) and key.casefold() in _FORBIDDEN_JSON_KEYS:
                raise ProtocolError(f"Diagnostic output contains forbidden key: {key!r}")
            _assert_no_forbidden_keys_or_paths(value, allow_keys=allow_keys)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_forbidden_keys_or_paths(item, allow_keys=allow_keys)
    elif isinstance(obj, str):
        if _ABS_VALUE_START_RE.search(obj):
            raise ProtocolError("Diagnostic output contains an absolute host path")


def _scrub_dict_keys(obj):
    if isinstance(obj, dict):
        cleaned = {}
        for key, value in obj.items():
            if isinstance(key, str) and key.casefold() in _FORBIDDEN_JSON_KEYS:
                continue
            cleaned[key] = _scrub_dict_keys(value)
        return cleaned
    if isinstance(obj, list):
        return [_scrub_dict_keys(item) for item in obj]
    if isinstance(obj, str):
        return sanitize_diagnostic_text(obj, max_chars=240)
    return obj


def validate_dev_split_policy(
    policy,
    *,
    planning_protocol=None,
    evaluator_id=None,
    units_from_data=None,
    other_policy=None,
) -> dict:
    """Validate dev_diag/dev_select split policy; fail closed on any violation."""
    if not isinstance(policy, dict) or set(policy) != {"schema", "diag_ratio", "seed"}:
        raise ProtocolError("dev_split_policy must contain exact keys {'schema', 'diag_ratio', 'seed'}")
    if policy["schema"] != DEV_SPLIT_SCHEMA:
        raise ProtocolError(f"dev_split_policy.schema must be {DEV_SPLIT_SCHEMA!r}")
    ratio = policy["diag_ratio"]
    if not _finite_number(ratio) or not (0.2 <= float(ratio) <= 0.8):
        raise ProtocolError("dev_split_policy.diag_ratio must be a finite float in [0.2, 0.8]")
    seed = policy["seed"]
    if type(seed) is not int:
        raise ProtocolError("dev_split_policy.seed must be an int (not bool/float/str)")

    normalized = {
        "schema": DEV_SPLIT_SCHEMA,
        "diag_ratio": float(ratio),
        "seed": seed,
    }

    if other_policy is not None:
        other = validate_dev_split_policy(other_policy)
        if other != normalized:
            raise ProtocolError("experiment.json and judgment-protocol.json declare conflicting dev_split_policy")

    if planning_protocol is not None and planning_protocol not in REGISTERED_PLANNING_PROTOCOLS:
        raise ProtocolError(
            "dev_split_policy is only permitted with planning_protocol in "
            "{'research-runtime/v1', 'research-runtime/v3'}"
        )

    if evaluator_id is not None:
        pack = evaluator_pack(evaluator_id)
        if getattr(pack, "task_shape", None) != ALIGNED_PREDICTION:
            raise ProtocolError("dev_split_policy is only supported for aligned_prediction domains")
        if getattr(pack, "units_from_data", False):
            raise ProtocolError("dev_split_policy is not permitted when units_from_data is True")

    if units_from_data is not None and units_from_data is not False:
        raise ProtocolError("dev_split_policy is not permitted when units_from_data is True")

    return normalized


def extract_dev_split_policy(
    spec: dict,
    protocol: dict | None = None,
    *,
    evaluator_id: str | None = None,
) -> dict | None:
    """Extract and validate dev_split_policy from spec/protocol if present; else None."""
    spec_policy = spec.get("dev_split_policy") if isinstance(spec, dict) else None
    proto_policy = protocol.get("dev_split_policy") if isinstance(protocol, dict) else None
    if spec_policy is None and proto_policy is None:
        return None
    primary = spec_policy if spec_policy is not None else proto_policy
    other = proto_policy if spec_policy is not None and proto_policy is not None else None
    meta = spec.get("metadata") if isinstance(spec, dict) else None
    planning_protocol = meta.get("planning_protocol") if isinstance(meta, dict) else None
    if evaluator_id is None and isinstance(spec, dict) and ("metric" in spec or "evaluator_id" in spec):
        evaluator_id = resolve_evaluator(spec)
    units_from_data = getattr(evaluator_pack(evaluator_id), "units_from_data", False) if evaluator_id else None
    return validate_dev_split_policy(
        primary,
        planning_protocol=planning_protocol,
        evaluator_id=evaluator_id,
        units_from_data=units_from_data,
        other_policy=other,
    )


def _normalize_slices(analysis_slices, evaluator_id: str) -> list[dict]:
    if analysis_slices is None:
        return []
    if not isinstance(analysis_slices, list) or len(analysis_slices) > 16:
        raise ProtocolError("analysis_slices must be a list with at most 16 items")
    seen = set()
    normalized = []
    for item in analysis_slices:
        if (
            not isinstance(item, dict)
            or set(item) != {"slice_id", "rule"}
            or not isinstance(item["slice_id"], str)
            or not _SLICE_ID_RE.fullmatch(item["slice_id"])
            or item["slice_id"] in seen
            or not isinstance(item["rule"], dict)
        ):
            raise ProtocolError("analysis slice identity or schema is invalid")
        seen.add(item["slice_id"])
        rule = item["rule"]
        kind, value = rule.get("kind"), rule.get("value")
        if kind in {"id_prefix", "not_id_prefix"}:
            valid = set(rule) == {"kind", "value"} and isinstance(value, str) and 0 < len(value) <= 32
        elif kind in {"abs_x_le", "abs_x_gt"}:
            valid = (
                set(rule) == {"kind", "value"}
                and evaluator_id in {"mse-v1", "mae-v1"}
                and _finite_number(value)
                and value >= 0
            )
        else:
            valid = False
        if not valid:
            raise ProtocolError("analysis slice rule is invalid for this evaluator")
        normalized.append(item)
    return normalized


def _row_matches_slice(row: dict, rule: dict) -> bool:
    kind, value = rule["kind"], rule["value"]
    if kind == "id_prefix":
        return row["id"].startswith(value)
    if kind == "not_id_prefix":
        return not row["id"].startswith(value)
    if kind == "abs_x_le":
        return abs(row["x"]) <= value
    if kind == "abs_x_gt":
        return abs(row["x"]) > value
    raise ProtocolError(f"unknown analysis slice rule: {kind!r}")


def row_group_key(row: dict, groups: dict) -> str:
    """Resolve group/unit key using ID-first, then integral-x lookup; fail closed."""
    if not isinstance(groups, dict) or not groups:
        raise ProtocolError("groups mapping must be a non-empty dict")
    row_id = str(row["id"])
    if row_id in groups:
        val = groups[row_id]
    elif (
        "x" in row
        and _finite_number(row["x"])
        and float(row["x"]).is_integer()
        and str(int(row["x"])) in groups
    ):
        val = groups[str(int(row["x"]))]
    else:
        raise ProtocolError(f"Row {row['id']!r} has no registered entry in groups")
    if not isinstance(val, (str, int)) or type(val) is bool or str(val) == "":
        raise ProtocolError(f"Invalid group value for row {row['id']!r}: {val!r}")
    return str(val)


def partition_dev_rows(
    dev_rows,
    evaluator_id: str,
    split_policy: dict,
    *,
    groups: dict | None = None,
    analysis_slices: list[dict] | None = None,
    analysis_slice_splits: list[str] | tuple[str, ...] | set[str] | None = None,
) -> dict:
    """Deterministically partition dev rows into disjoint dev_diag and dev_select folds."""
    policy = validate_dev_split_policy(split_policy, evaluator_id=evaluator_id)
    pack = evaluator_pack(evaluator_id)
    pack.validate_rows(dev_rows, "dev")

    if analysis_slice_splits is None:
        slice_splits = ["dev", "test"]
    else:
        if (
            not isinstance(analysis_slice_splits, (list, tuple, set))
            or not analysis_slice_splits
            or any(not isinstance(s, str) or s not in {"dev", "test"} for s in analysis_slice_splits)
        ):
            raise ProtocolError("analysis_slice_splits must be a nonempty subset of {'dev', 'test'}")
        slice_splits = list(analysis_slice_splits)

    dev_slices = (
        _normalize_slices(analysis_slices, evaluator_id)
        if (analysis_slices and "dev" in slice_splits)
        else []
    )

    if groups is not None:
        if not isinstance(groups, dict) or not groups:
            raise ProtocolError("groups must be a non-empty dict when provided")

    units_map: dict[str, list[dict]] = {}
    for row in dev_rows:
        unit_key = row_group_key(row, groups) if groups is not None else row["id"]
        units_map.setdefault(unit_key, []).append(row)

    if len(units_map) < 2:
        raise ProtocolError("At least 2 independent units are required to partition dev into dev_diag and dev_select")

    row_slice_membership: dict[str, tuple[str, ...]] = {}
    for row in dev_rows:
        matched = tuple(s["slice_id"] for s in dev_slices if _row_matches_slice(row, s["rule"]))
        row_slice_membership[row["id"]] = matched

    strata: dict[tuple, list[str]] = {}
    is_label_domain = evaluator_id in _LABEL_DOMAINS
    for unit_key, u_rows in units_map.items():
        slice_sig = tuple(sorted({sid for r in u_rows for sid in row_slice_membership[r["id"]]})) or ("__default__",)
        if is_label_domain:
            label_sig = tuple(sorted({r["label"] for r in u_rows}))
            stratum = (slice_sig, label_sig)
        else:
            stratum = (slice_sig,)
        strata.setdefault(stratum, []).append(unit_key)

    seed = policy["seed"]
    diag_ratio = policy["diag_ratio"]

    diag_units: set[str] = set()
    select_units: set[str] = set()
    singleton_units: list[tuple[str, str]] = []

    for stratum in sorted(strata):
        stratum_str = canonical(stratum)
        u_list = sorted(strata[stratum])
        ordered = sorted(
            u_list,
            key=lambda u: (
                hashlib.sha256(f"{seed}:{stratum_str}:{u}".encode("utf-8")).hexdigest(),
                u,
            ),
        )
        n_units = len(ordered)
        if n_units == 1:
            singleton_units.append((stratum_str, ordered[0]))
            continue
        k = max(1, min(n_units - 1, round(n_units * diag_ratio)))
        diag_units.update(ordered[:k])
        select_units.update(ordered[k:])

    if singleton_units:
        singleton_units.sort(
            key=lambda item: (
                hashlib.sha256(f"{seed}:{item[0]}:{item[1]}".encode("utf-8")).hexdigest(),
                item[1],
            )
        )
        total_units = len(units_map)
        target_total_diag = max(1, min(total_units - 1, round(total_units * diag_ratio)))
        for _, u in singleton_units:
            remaining_after = total_units - len(diag_units) - len(select_units) - 1
            # Never starve dev_select or dev_diag
            if len(select_units) == 0 and remaining_after == 0:
                select_units.add(u)
            elif len(diag_units) < target_total_diag and (len(select_units) + remaining_after) >= 1:
                diag_units.add(u)
            else:
                select_units.add(u)

    diag_id_set = {r["id"] for u in diag_units for r in units_map[u]}
    select_id_set = {r["id"] for u in select_units for r in units_map[u]}

    diag_rows = [r for r in dev_rows if r["id"] in diag_id_set]
    select_rows = [r for r in dev_rows if r["id"] in select_id_set]

    all_ids = {r["id"] for r in dev_rows}
    if not diag_rows or not select_rows or (diag_id_set & select_id_set) or (diag_id_set | select_id_set) != all_ids:
        raise ProtocolError("dev_diag / dev_select partition failed disjoint/exhaustive invariant")

    for sl in dev_slices:
        sid = sl["slice_id"]
        rule = sl["rule"]
        if not any(_row_matches_slice(r, rule) for r in diag_rows):
            raise ProtocolError(f"Registered dev slice {sid!r} has 0 rows in dev_diag")
        if not any(_row_matches_slice(r, rule) for r in select_rows):
            raise ProtocolError(f"Registered dev slice {sid!r} has 0 rows in dev_select")

    if evaluator_id == "binary-f1-v1":
        for fold_name, f_rows in (("dev_diag", diag_rows), ("dev_select", select_rows)):
            if not any(r["label"] == 1 for r in f_rows):
                raise ProtocolError(f"binary-f1-v1 requires >= 1 positive (label==1) row in {fold_name}")
    elif evaluator_id == "mlebench-pizza-auc-v1":
        for fold_name, f_rows in (("dev_diag", diag_rows), ("dev_select", select_rows)):
            if {r["label"] for r in f_rows} != {0, 1}:
                raise ProtocolError(f"mlebench-pizza-auc-v1 requires both label 0 and 1 in {fold_name}")
    elif evaluator_id in {"multiclass-macro-f1-v1", "mlebench-spooky-logloss-v1"}:
        expected_labels = {r["label"] for r in dev_rows}
        if len(expected_labels) < 2:
            raise ProtocolError(f"{evaluator_id} requires >= 2 classes in dev")
        for fold_name, f_rows in (("dev_diag", diag_rows), ("dev_select", select_rows)):
            if {r["label"] for r in f_rows} != expected_labels:
                raise ProtocolError(f"{evaluator_id} requires all dev classes in {fold_name}")

    return {
        "schema": DEV_SPLIT_SCHEMA,
        "diag_ratio": diag_ratio,
        "seed": seed,
        "dev_diag_ids": [r["id"] for r in diag_rows],
        "dev_select_ids": [r["id"] for r in select_rows],
        "dev_diag_units": sorted(diag_units),
        "dev_select_units": sorted(select_units),
        "n_dev_diag": len(diag_rows),
        "n_dev_select": len(select_rows),
        "n_dev_diag_units": len(diag_units),
        "n_dev_select_units": len(select_units),
    }


def row_error_definition(evaluator_id: str) -> str:
    if evaluator_id == "mse-v1":
        return "squared_error"
    if evaluator_id in {"mae-v1", "vector-mae-v1"}:
        return "abs_error"
    if evaluator_id == "mlebench-nomad-rmsle-v1":
        return "mean_abs_log1p_error"
    if evaluator_id in {"binary-accuracy-v1", "binary-f1-v1", "multiclass-macro-f1-v1"}:
        return "zero_one_error"
    if evaluator_id == "mlebench-spooky-logloss-v1":
        return "neg_log_prob"
    if evaluator_id == "mlebench-pizza-auc-v1":
        return "abs_prob_error"
    pack = evaluator_pack(evaluator_id)
    if getattr(pack, "target_field", None) == "y":
        return "abs_error"
    return "zero_one_error"


def row_error(row: dict, prediction, evaluator_id: str) -> float:
    """Compute per-row residual/error for a validated prediction."""
    if evaluator_id == "mse-v1":
        return float((float(prediction) - float(row["y"])) ** 2)
    if evaluator_id in {"mae-v1", "vector-mae-v1"}:
        return float(abs(float(prediction) - float(row["y"])))
    if evaluator_id == "mlebench-nomad-rmsle-v1":
        e0 = abs(math.log1p(float(prediction[0])) - math.log1p(float(row["y"][0])))
        e1 = abs(math.log1p(float(prediction[1])) - math.log1p(float(row["y"][1])))
        return float(0.5 * (e0 + e1))
    if evaluator_id in {"binary-accuracy-v1", "binary-f1-v1", "multiclass-macro-f1-v1"}:
        return 1.0 if prediction != row["label"] else 0.0
    if evaluator_id == "mlebench-spooky-logloss-v1":
        return float(-math.log(float(prediction[row["label"]])))
    if evaluator_id == "mlebench-pizza-auc-v1":
        return float(abs(float(prediction) - float(row["label"])))
    pack = evaluator_pack(evaluator_id)
    target_field = getattr(pack, "target_field", "y")
    if target_field == "y" and _finite_number(row.get("y")) and _finite_number(prediction):
        return float(abs(float(prediction) - float(row["y"])))
    return 1.0 if prediction != row.get(target_field) else 0.0


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _pearson_corr(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    mx = statistics.mean(xs)
    my = statistics.mean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx <= 1e-12 or dy <= 1e-12:
        return 0.0
    val = num / (dx * dy)
    if not math.isfinite(val):
        return 0.0
    return max(-1.0, min(1.0, float(val)))


def _extract_feature_matrix(
    rows: list[dict],
    evaluator_id: str,
    spec: dict,
    protocol: dict | None,
) -> tuple[list[tuple[int, str]], list[list[float]]]:
    pack = evaluator_pack(evaluator_id)
    raw_schema = (protocol or {}).get("feature_schema", spec.get("feature_schema"))
    schema_names: dict[int, str] = {}
    if isinstance(raw_schema, list):
        for entry in raw_schema:
            if isinstance(entry, dict) and type(entry.get("index")) is int and isinstance(entry.get("name"), str):
                schema_names[entry["index"]] = sanitize_diagnostic_text(entry["name"], max_chars=64) or f"f{entry['index']}"

    if getattr(pack, "vector_field", None) == "features":
        dim = len(rows[0]["features"])
        specs = [(i, schema_names.get(i, f"f{i}")) for i in range(dim)]
        matrix = [[float(v) for v in row["features"]] for row in rows]
        return specs, matrix

    proto_features = (protocol or {}).get("features")
    if isinstance(proto_features, dict) and proto_features:
        vectors: list[list[float]] = []
        for row in rows:
            rid = str(row["id"])
            if rid in proto_features:
                vec = proto_features[rid]
            elif (
                "x" in row
                and _finite_number(row["x"])
                and float(row["x"]).is_integer()
                and str(int(row["x"])) in proto_features
            ):
                vec = proto_features[str(int(row["x"]))]
            else:
                raise ProtocolError(f"Row {row['id']!r} missing from protocol['features']")
            if not isinstance(vec, list) or not vec or any(not _finite_number(v) for v in vec):
                raise ProtocolError(f"Invalid feature vector for row {row['id']!r}")
            vectors.append([float(v) for v in vec])
        dim = len(vectors[0])
        specs = [(i, schema_names.get(i, f"f{i}")) for i in range(dim)]
        return specs, vectors

    if "x" in rows[0] and _finite_number(rows[0]["x"]):
        name = schema_names.get(0, "x")
        return [(0, name)], [[float(row["x"])] for row in rows]

    return [], []


def _compute_per_row_mean_errors(
    rows: list[dict],
    predictions: list[dict],
    evaluator_id: str,
) -> tuple[dict[str, float], int]:
    if not predictions:
        raise ProtocolError("predictions list must be non-empty for aligned residual diagnostics")
    pack = evaluator_pack(evaluator_id)
    row_id_set = {row["id"] for row in rows}
    accum = {row["id"]: 0.0 for row in rows}
    non_finite_count = 0
    for item in predictions:
        if not isinstance(item, dict) or "path" not in item:
            raise ProtocolError("prediction manifest entry missing 'path'")
        pred_path = Path(item["path"])
        if not pred_path.is_file():
            raise ProtocolError(f"Prediction artifact is missing: {pred_path.name}")
        if "sha256" in item and file_hash(pred_path) != item["sha256"]:
            raise ProtocolError(f"Prediction artifact hash mismatch: {pred_path.name}")
        raw_preds = read_json(pred_path)
        if not isinstance(raw_preds, list):
            raise ProtocolError("Prediction artifact must be a JSON list")
        filtered = [p for p in raw_preds if isinstance(p, dict) and p.get("id") in row_id_set]
        aligned = pack.validated_values(rows, filtered)
        for row in rows:
            err = row_error(row, aligned[row["id"]], evaluator_id)
            if not math.isfinite(err):
                non_finite_count += 1
                raise ProtocolError("Non-finite residual encountered during diagnostics")
            accum[row["id"]] += err
    n_seeds = float(len(predictions))
    return {rid: total / n_seeds for rid, total in accum.items()}, non_finite_count


def _write_diagnostic_atomic(run_dir: Path, diag_id: str, artifact: dict) -> dict:
    _assert_no_forbidden_keys_or_paths(artifact)
    encoded = canonical(artifact).encode("utf-8")
    if len(encoded) > DIAG_MAX_BYTES:
        raise ProtocolError(f"Diagnostic artifact {diag_id} exceeds {DIAG_MAX_BYTES} byte cap ({len(encoded)} bytes)")

    run_dir_path = Path(run_dir)
    _check_plain_ancestors(run_dir_path)
    diag_dir = run_dir_path / "diagnostics"
    if diag_dir.exists():
        _check_plain_ancestors(diag_dir)
    diag_dir.mkdir(parents=True, exist_ok=True)
    _check_plain_ancestors(diag_dir)

    target = diag_dir / f"{diag_id}.json"
    if target.exists():
        _check_plain_ancestors(target)
        existing = read_json(target)
        if digest(existing) != digest(artifact):
            raise ProtocolError(f"Diagnostic artifact identity conflict for {diag_id}")
        return existing

    tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(canonical(artifact) + "\n", encoding="utf-8")
    delays = (0.0, 0.05, 0.1, 0.2, 0.4, 0.8)
    for index, delay in enumerate(delays):
        if delay:
            time.sleep(delay)
        if target.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
            _check_plain_ancestors(target)
            existing = read_json(target)
            if digest(existing) != digest(artifact):
                raise ProtocolError(f"Diagnostic artifact identity conflict for {diag_id}")
            return existing
        try:
            tmp.replace(target)
            return artifact
        except PermissionError:
            if index == len(delays) - 1:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
    return artifact


def _enforce_diag_size_cap(artifact: dict) -> dict:
    while len(canonical(artifact).encode("utf-8")) > DIAG_MAX_BYTES:
        if artifact["feature_error_signals"]:
            artifact["feature_error_signals"].pop()
        elif len(artifact["slice_comparison"]) > 1:
            artifact["slice_comparison"].pop()
        elif len(artifact["worst_subgroups"]) > 1:
            artifact["worst_subgroups"].pop()
        elif artifact["slice_comparison"]:
            artifact["slice_comparison"].pop()
        elif artifact["worst_subgroups"]:
            artifact["worst_subgroups"].pop()
        else:
            break
    return artifact


def generate_and_store_diagnostics(
    *,
    run_dir: Path | str,
    project: Path | str,
    spec: dict,
    study_id: str,
    run_id: str,
    design_id: str,
    hypothesis_id: str,
    hypothesis_version: int = 1,
    input_hashes: dict | None = None,
    evaluator_id: str | None = None,
    predictions: list[dict] | None = None,
    evaluation_request: dict | None = None,
    request_sha256: str | None = None,
    baseline_run_id: str | None = None,
    baseline_predictions: list[dict] | None = None,
    protocol: dict | None = None,
    allowed_row_ids=None,
    source_split: str | None = None,
    split: str = "dev",
) -> dict:
    """Compute leak-free residual/error-attribution diagnostics and write <run_dir>/diagnostics/DIAG-*.json."""
    assert_dev_split_scope(split=split)
    if source_split is not None:
        assert_dev_split_scope(split=source_split)

    project_path = Path(project)
    run_dir_path = Path(run_dir)
    if "dev" not in spec or not isinstance(spec["dev"], str):
        raise ProtocolError("spec['dev'] is required for diagnostics")
    dev_rel = spec["dev"]
    dataset_path = assert_dev_path_safe(
        project_path / dev_rel,
        project=project_path,
        spec=spec,
        run_dir=run_dir_path,
        split=split,
    )
    if not dataset_path.is_file():
        raise ProtocolError(f"Development dataset is missing: {dev_rel}")
    dataset_sha256 = file_hash(dataset_path)
    if input_hashes is not None:
        if dev_rel not in input_hashes or input_hashes[dev_rel] != dataset_sha256:
            raise ProtocolError("Development dataset hash differs from preregistered input_hashes")

    if evaluation_request is not None:
        if "dataset" in evaluation_request:
            req_ds = assert_dev_path_safe(
                evaluation_request["dataset"],
                project=project_path,
                spec=spec,
                run_dir=run_dir_path,
                split=split,
            )
            if req_ds != dataset_path:
                raise ProtocolError("Evaluation request dataset differs from spec['dev']")
        if "dataset_sha256" in evaluation_request and evaluation_request["dataset_sha256"] != dataset_sha256:
            raise ProtocolError("Evaluation request dataset_sha256 mismatch")
        if predictions is None:
            predictions = evaluation_request.get("predictions")

    evaluator_id = evaluator_id or (evaluation_request or {}).get("evaluator_id") or resolve_evaluator(spec)
    pack = evaluator_pack(evaluator_id)
    primary_spec = evaluator_metric(evaluator_id)

    if protocol is None and "judgment-protocol.json" in spec.get("provenance_files", []):
        proto_path = assert_dev_path_safe(
            project_path / "judgment-protocol.json",
            project=project_path,
            spec=spec,
            run_dir=run_dir_path,
        )
        if proto_path.is_file():
            if input_hashes is not None and "judgment-protocol.json" in input_hashes:
                if file_hash(proto_path) != input_hashes["judgment-protocol.json"]:
                    raise ProtocolError("judgment-protocol.json hash mismatch")
            protocol = read_json(proto_path)

    if source_split is None:
        source_split = "dev_diag" if allowed_row_ids is not None else "dev"

    if request_sha256 is None:
        if evaluation_request is not None:
            request_sha256 = digest(evaluation_request)
        else:
            request_sha256 = digest({
                "predictions": predictions or [],
                "allowed_row_ids": sorted(set(allowed_row_ids)) if allowed_row_ids is not None else None,
            })

    identity_payload = {
        "schema": DIAG_SCHEMA,
        "study_id": study_id,
        "run_id": run_id,
        "design_id": design_id,
        "hypothesis_id": hypothesis_id,
        "hypothesis_version": hypothesis_version,
        "source_split": source_split,
        "dataset_sha256": dataset_sha256,
        "request_sha256": request_sha256,
        "baseline_run_id": baseline_run_id,
    }
    diag_id = "DIAG-" + digest(identity_payload)[:16]

    if getattr(pack, "task_shape", None) != ALIGNED_PREDICTION:
        if allowed_row_ids is not None or source_split == "dev_diag":
            raise ProtocolError("dev_diag split is only supported for aligned_prediction domains")
        raw_rows = read_json(dataset_path)
        n_rows = len(raw_rows) if isinstance(raw_rows, list) else 0
        artifact = {
            "schema": DIAG_SCHEMA,
            "diag_id": diag_id,
            "trust": "unverified_diagnostic_attribution",
            "study_id": study_id,
            "run_id": run_id,
            "design_id": design_id,
            "hypothesis_id": hypothesis_id,
            "hypothesis_version": hypothesis_version,
            "source_split": source_split,
            "n_rows": n_rows,
            "metric": {"name": primary_spec.name, "direction": primary_spec.direction},
            "residual_quantiles": {},
            "worst_subgroups": [],
            "slice_comparison": [],
            "feature_error_signals": [],
            "execution_failure_mode": {
                "error_type": "unsupported_task_shape",
                "stage": "diagnostics",
                "non_finite_count": 0,
                "reason": sanitize_diagnostic_text(
                    f"task_shape={pack.task_shape} does not support per-row residual diagnostics"
                ),
            },
        }
        artifact = _enforce_diag_size_cap(artifact)
        return _write_diagnostic_atomic(run_dir_path, diag_id, artifact)

    for pred_list in (predictions, baseline_predictions):
        if pred_list:
            for item in pred_list:
                if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                    raise ProtocolError("prediction manifest item must specify path")
                assert_dev_path_safe(
                    item["path"],
                    project=project_path,
                    spec=spec,
                    run_dir=None,
                    split=split,
                )

    dev_rows = dataset(dataset_path, evaluator_id)
    if allowed_row_ids is not None:
        allowed_set = set(allowed_row_ids)
        all_row_ids = {r["id"] for r in dev_rows}
        if not allowed_set or not allowed_set <= all_row_ids:
            raise ProtocolError("allowed_row_ids must be a nonempty subset of dev row IDs")
        dev_rows = [r for r in dev_rows if r["id"] in allowed_set]

    cand_err_map, non_finite_count = _compute_per_row_mean_errors(
        dev_rows, predictions or [], evaluator_id
    )
    base_err_map = None
    if baseline_run_id is not None and baseline_predictions:
        base_err_map, _ = _compute_per_row_mean_errors(
            dev_rows, baseline_predictions, evaluator_id
        )

    errors_sorted = sorted(cand_err_map[r["id"]] for r in dev_rows)
    residual_quantiles = {
        "error_definition": row_error_definition(evaluator_id),
        "min": float(errors_sorted[0]),
        "p10": _quantile(errors_sorted, 0.10),
        "p25": _quantile(errors_sorted, 0.25),
        "p50": _quantile(errors_sorted, 0.50),
        "p75": _quantile(errors_sorted, 0.75),
        "p90": _quantile(errors_sorted, 0.90),
        "p99": _quantile(errors_sorted, 0.99),
        "max": float(errors_sorted[-1]),
        "mean": float(statistics.mean(errors_sorted)),
        "std": float(statistics.stdev(errors_sorted)) if len(errors_sorted) > 1 else 0.0,
        "non_finite_count": int(non_finite_count),
    }

    feature_specs, feature_matrix = _extract_feature_matrix(dev_rows, evaluator_id, spec, protocol)
    feature_error_signals: list[dict] = []
    if feature_specs and feature_matrix:
        err_vec = [cand_err_map[r["id"]] for r in dev_rows]
        top_k = max(1, math.ceil(0.10 * len(dev_rows)))
        ranked_indices = sorted(
            range(len(dev_rows)),
            key=lambda idx: (-err_vec[idx], dev_rows[idx]["id"]),
        )[:top_k]
        for col_pos, (feat_idx, feat_name) in enumerate(feature_specs):
            col_vals = [row_vec[col_pos] for row_vec in feature_matrix]
            overall_mean = float(statistics.mean(col_vals))
            overall_std = float(statistics.stdev(col_vals)) if len(col_vals) > 1 else 0.0
            top_decile_mean = float(statistics.mean(col_vals[i] for i in ranked_indices))
            shift_z = (
                float((top_decile_mean - overall_mean) / overall_std)
                if overall_std > 1e-12
                else 0.0
            )
            corr = _pearson_corr(col_vals, err_vec)
            feature_error_signals.append({
                "feature_index": feat_idx,
                "feature_name": sanitize_diagnostic_text(feat_name, max_chars=64) or f"f{feat_idx}",
                "abs_error_corr": corr,
                "top_decile_err_mean": top_decile_mean,
                "overall_mean": overall_mean,
                "slice_shift_z": shift_z,
            })
        feature_error_signals.sort(key=lambda item: (-abs(item["abs_error_corr"]), item["feature_index"]))
        feature_error_signals = feature_error_signals[:FEATURE_SIGNALS_CAP]

    slice_splits = spec.get("analysis_slice_splits", ["dev", "test"])
    raw_slices = spec.get("analysis_slices", [])
    dev_slices = (
        _normalize_slices(raw_slices, evaluator_id)
        if (raw_slices and isinstance(slice_splits, list) and "dev" in slice_splits)
        else []
    )

    subgroups: list[dict] = []
    slice_comparison: list[dict] = []

    if dev_slices:
        for sl in dev_slices:
            sid = sl["slice_id"]
            rule = sl["rule"]
            matched = [r for r in dev_rows if _row_matches_slice(r, rule)]
            if not matched:
                continue
            c_errs = sorted(cand_err_map[r["id"]] for r in matched)
            c_mean = float(statistics.mean(c_errs))
            p90 = _quantile(c_errs, 0.90)
            b_mean = (
                float(statistics.mean(base_err_map[r["id"]] for r in matched))
                if base_err_map is not None
                else None
            )
            delta = float(b_mean - c_mean) if b_mean is not None else None
            rel_imp = (
                float((b_mean - c_mean) / b_mean)
                if (b_mean is not None and abs(b_mean) > 1e-12)
                else None
            )
            scope_id = f"dev:slice:{sid}"
            subgroups.append({
                "slice_id": sid,
                "scope": scope_id,
                "kind": "registered_slice",
                "n": len(matched),
                "candidate_error": c_mean,
                "baseline_error": b_mean,
                "delta_vs_baseline": delta,
                "p90_error": p90,
            })
            slice_comparison.append({
                "slice_id": sid,
                "scope": scope_id,
                "n": len(matched),
                "candidate_error": c_mean,
                "baseline_error": b_mean,
                "relative_improvement": rel_imp,
            })

    if not subgroups:
        auto_groups: list[tuple[str, list[dict]]] = []
        if feature_error_signals and feature_specs and feature_matrix:
            top_feat_idx = feature_error_signals[0]["feature_index"]
            col_pos = next(pos for pos, (idx, _) in enumerate(feature_specs) if idx == top_feat_idx)
            paired = sorted(
                ((feature_matrix[i][col_pos], dev_rows[i]) for i in range(len(dev_rows))),
                key=lambda item: (item[0], item[1]["id"]),
            )
            n_bins = 4 if len(paired) >= 12 else (3 if len(paired) >= 3 else 1)
            bin_size = len(paired) / n_bins
            for b_idx in range(n_bins):
                start = int(round(b_idx * bin_size))
                end = int(round((b_idx + 1) * bin_size))
                chunk = [item[1] for item in paired[start:end]]
                if chunk:
                    auto_groups.append((f"feature_bin:f{top_feat_idx}:q{b_idx}", chunk))
        elif getattr(pack, "target_field", None) == "label":
            by_label: dict = {}
            for r in dev_rows:
                by_label.setdefault(r["label"], []).append(r)
            for lbl in sorted(by_label):
                auto_groups.append((f"label:{lbl}", by_label[lbl]))

        for sid, matched in auto_groups:
            c_errs = sorted(cand_err_map[r["id"]] for r in matched)
            c_mean = float(statistics.mean(c_errs))
            p90 = _quantile(c_errs, 0.90)
            b_mean = (
                float(statistics.mean(base_err_map[r["id"]] for r in matched))
                if base_err_map is not None
                else None
            )
            delta = float(b_mean - c_mean) if b_mean is not None else None
            rel_imp = (
                float((b_mean - c_mean) / b_mean)
                if (b_mean is not None and abs(b_mean) > 1e-12)
                else None
            )
            scope_id = f"dev:auto:{sid}"
            subgroups.append({
                "slice_id": sid,
                "scope": scope_id,
                "kind": "auto_subgroup",
                "n": len(matched),
                "candidate_error": c_mean,
                "baseline_error": b_mean,
                "delta_vs_baseline": delta,
                "p90_error": p90,
            })
            if base_err_map is not None:
                slice_comparison.append({
                    "slice_id": sid,
                    "scope": scope_id,
                    "n": len(matched),
                    "candidate_error": c_mean,
                    "baseline_error": b_mean,
                    "relative_improvement": rel_imp,
                })

    subgroups.sort(key=lambda item: (-item["candidate_error"], item["slice_id"]))
    worst_subgroups = subgroups[:WORST_SUBGROUPS_CAP]
    slice_comparison = slice_comparison[:SLICE_COMPARISON_CAP]

    artifact = {
        "schema": DIAG_SCHEMA,
        "diag_id": diag_id,
        "trust": "unverified_diagnostic_attribution",
        "study_id": study_id,
        "run_id": run_id,
        "design_id": design_id,
        "hypothesis_id": hypothesis_id,
        "hypothesis_version": hypothesis_version,
        "source_split": source_split,
        "n_rows": len(dev_rows),
        "metric": {"name": primary_spec.name, "direction": primary_spec.direction},
        "residual_quantiles": residual_quantiles,
        "worst_subgroups": worst_subgroups,
        "slice_comparison": slice_comparison,
        "feature_error_signals": feature_error_signals,
        "execution_failure_mode": None,
    }
    artifact = _enforce_diag_size_cap(artifact)
    return _write_diagnostic_atomic(run_dir_path, diag_id, artifact)


def record_failure_diagnostic(
    *,
    run_dir: Path | str,
    study_id: str,
    run_id: str,
    design_id: str,
    hypothesis_id: str,
    hypothesis_version: int = 1,
    evaluator_id: str,
    metric: dict | None = None,
    error_type: str,
    stage: str,
    reason: str,
    non_finite_count: int = 0,
    source_split: str = "dev",
    split: str = "dev",
    scope: str | None = None,
    dataset_sha256: str = "",
) -> dict:
    """Persist a bounded failure diagnostic sidecar for failed candidate dev execution."""
    assert_dev_split_scope(split=split, scope=scope)
    assert_dev_split_scope(split=source_split)

    run_dir_path = Path(run_dir)
    _check_plain_ancestors(run_dir_path)

    if metric is None:
        primary_spec = evaluator_metric(evaluator_id)
        metric = {"name": primary_spec.name, "direction": primary_spec.direction}

    clean_error_type = sanitize_diagnostic_text(error_type, max_chars=80) or "ExecutionError"
    clean_stage = sanitize_diagnostic_text(stage, max_chars=80) or "development"
    clean_reason = sanitize_diagnostic_text(reason, max_chars=240) or clean_error_type
    nf_count = int(non_finite_count) if type(non_finite_count) is int and non_finite_count >= 0 else 0

    identity_payload = {
        "schema": DIAG_SCHEMA,
        "kind": "execution_failure",
        "study_id": study_id,
        "run_id": run_id,
        "design_id": design_id,
        "hypothesis_id": hypothesis_id,
        "hypothesis_version": hypothesis_version,
        "source_split": source_split,
        "dataset_sha256": dataset_sha256,
        "error_type": clean_error_type,
        "stage": clean_stage,
        "reason": clean_reason,
        "non_finite_count": nf_count,
    }
    diag_id = "DIAG-" + digest(identity_payload)[:16]

    artifact = {
        "schema": DIAG_SCHEMA,
        "diag_id": diag_id,
        "trust": "unverified_diagnostic_attribution",
        "study_id": study_id,
        "run_id": run_id,
        "design_id": design_id,
        "hypothesis_id": hypothesis_id,
        "hypothesis_version": hypothesis_version,
        "source_split": source_split,
        "n_rows": 0,
        "metric": metric,
        "residual_quantiles": {},
        "worst_subgroups": [],
        "slice_comparison": [],
        "feature_error_signals": [],
        "execution_failure_mode": {
            "error_type": clean_error_type,
            "stage": clean_stage,
            "non_finite_count": nf_count,
            "reason": clean_reason,
        },
    }
    artifact = _enforce_diag_size_cap(artifact)
    return _write_diagnostic_atomic(run_dir_path, diag_id, artifact)


def _validate_loaded_diagnostic(item, expected_stem: str) -> dict | None:
    if not isinstance(item, dict):
        return None
    if item.get("schema") != DIAG_SCHEMA:
        return None
    diag_id = item.get("diag_id")
    if not isinstance(diag_id, str) or diag_id != expected_stem or not _DIAG_ID_RE.fullmatch(diag_id):
        return None
    if item.get("trust") != "unverified_diagnostic_attribution":
        return None
    try:
        _assert_no_forbidden_keys_or_paths(item)
    except ProtocolError:
        return None
    return item


def load_diagnostics(run_dir: Path | str | None) -> list[dict]:
    """Read-only loader for validated DIAG-*.json sidecars under <run_dir>/diagnostics/."""
    if run_dir is None:
        return []
    run_dir_path = Path(run_dir)
    diag_dir = run_dir_path / "diagnostics"
    if not diag_dir.is_dir():
        return []
    _check_plain_ancestors(run_dir_path)
    _check_plain_ancestors(diag_dir)
    loaded: list[dict] = []
    for path in sorted(diag_dir.glob("DIAG-*.json")):
        if not path.is_file():
            continue
        _check_plain_ancestors(path)
        if not _DIAG_ID_RE.fullmatch(path.stem):
            continue
        try:
            raw = read_json(path)
        except Exception:
            continue
        valid = _validate_loaded_diagnostic(raw, path.stem)
        if valid is not None:
            loaded.append(valid)
    loaded.sort(
        key=lambda item: (
            str(item.get("hypothesis_id", "")),
            int(item.get("hypothesis_version", 0))
            if type(item.get("hypothesis_version")) is int
            else 0,
            str(item.get("diag_id", "")),
        )
    )
    return loaded


def diagnostic_ids(run_dirs) -> list[str]:
    """Read-only enumeration of valid DIAG-* IDs across one or more run_dirs."""
    if run_dirs is None:
        return []
    if isinstance(run_dirs, (str, os.PathLike)):
        dirs = [run_dirs]
    else:
        dirs = list(run_dirs)
    seen: set[str] = set()
    for root in dirs:
        if root is None:
            continue
        for item in load_diagnostics(root):
            seen.add(item["diag_id"])
    return sorted(seen)


def _compact_context_entry(item: dict) -> dict:
    return {
        "diag_id": item["diag_id"],
        "run_id": item.get("run_id"),
        "design_id": item.get("design_id"),
        "hypothesis_id": item.get("hypothesis_id"),
        "hypothesis_version": item.get("hypothesis_version"),
        "source_split": item.get("source_split"),
        "n_rows": item.get("n_rows"),
        "metric": item.get("metric"),
        "residual_quantiles": item.get("residual_quantiles", {}),
        "worst_subgroups": list(item.get("worst_subgroups", []))[:3],
        "slice_comparison": list(item.get("slice_comparison", []))[:4],
        "feature_error_signals": list(item.get("feature_error_signals", []))[:5],
        "execution_failure_mode": item.get("execution_failure_mode"),
    }


def project_diagnostics_context(run_dir: Path | str | None) -> dict:
    """Strictly read-only bounded projection of diagnostics into ResearchRuntime.context()."""
    loaded = load_diagnostics(run_dir)
    truncated = len(loaded) > DIAG_CONTEXT_MAX_ENTRIES
    entries = [_compact_context_entry(item) for item in loaded[:DIAG_CONTEXT_MAX_ENTRIES]]

    result = {
        "schema": DIAG_CONTEXT_SCHEMA,
        "trust": "unverified_diagnostic_attribution",
        "cannot_substitute_for_observation_or_claim": True,
        "entries": entries,
        "truncated": truncated,
    }

    while len(canonical(result).encode("utf-8")) > DIAG_CONTEXT_MAX_BYTES and entries:
        trimmed_inner = False
        for entry in reversed(entries):
            if entry["feature_error_signals"]:
                entry["feature_error_signals"].pop()
                trimmed_inner = True
                truncated = True
                break
            if entry["slice_comparison"]:
                entry["slice_comparison"].pop()
                trimmed_inner = True
                truncated = True
                break
            if entry["worst_subgroups"]:
                entry["worst_subgroups"].pop()
                trimmed_inner = True
                truncated = True
                break
        if not trimmed_inner:
            entries.pop()
            truncated = True
        result["truncated"] = truncated

    _assert_no_forbidden_keys_or_paths(result)
    return result


__all__ = [
    "DEV_SPLIT_SCHEMA",
    "DIAG_CONTEXT_MAX_BYTES",
    "DIAG_CONTEXT_MAX_ENTRIES",
    "DIAG_CONTEXT_SCHEMA",
    "DIAG_MAX_BYTES",
    "DIAG_SCHEMA",
    "assert_dev_path_safe",
    "assert_dev_split_scope",
    "diagnostic_ids",
    "extract_dev_split_policy",
    "generate_and_store_diagnostics",
    "load_diagnostics",
    "partition_dev_rows",
    "project_diagnostics_context",
    "record_failure_diagnostic",
    "row_error",
    "row_error_definition",
    "row_group_key",
    "sanitize_diagnostic_text",
    "validate_dev_split_policy",
]
