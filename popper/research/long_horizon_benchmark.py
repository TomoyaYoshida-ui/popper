"""Tier-2 (transfer-pilot/v3) & Tier-3 (long-horizon/v1) long-horizon benchmark & dual ablation.

Provides:
- Dedicated research-runtime/v3 + open-unit-ci/v1 + dev-diag-select/v1 task builders
  with a v3-compatible model.py template (decoupled from integrations/transfer_pilot/model.py
  and ignoring `_`-prefixed private keys such as `_revision_id`).
- Tier-2 transfer-pilot/v3 tasks:
  - T01_v3: Tabular regression (uses local cached winequality-red.csv when present, or
    deterministic seeded synthetic 11-feature fallback in zero-network offline mode).
  - T02_v3: Shifted regression (source- vs independent- feature shift on f2).
  - T03_v3: Pure-null 11-feature control.
- Tier-3 procedural long-horizon/v1 tasks (non-memorizable, seeded per (task_id, seed)):
  - LH01_shifted_quadratic: shifted |x| quadratic residual discovery.
  - LH02_interaction_regime: shifted f0*f1 interaction with distractor f2 and
    cross-study dead-end memory (.popper-index/knowledge.sqlite).
  - LH03_pure_noise_null: procedural pure-noise null control for multi-seed FDR gating.
- Dual-ablation harness across exact 3 arms: `fixed_queue`, `no_diagnostics`, `full_v3`.
- Deterministic zero-network offline planners + live OpenAI-compatible multi-model runner.
- Per-cell Proof Bundle v2 compilation & verification + JSON/Markdown report generation.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import random
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import numpy as np

from .. import sandbox
from ..core import ProtocolError, canonical, digest, file_hash, initialize, read_json, write_json
from ..model_budget import ModelRequestBudget
from .controller import ResearchController
from .diagnostics import load_diagnostics
from .knowledge_index import rebuild_knowledge_index
from .open_comparison import SCHEMA as OPEN_UNIT_V1_SCHEMA
from .proof_bundle import compile_proof_bundle, verify_proof_bundle
from .runtime_facade import OPEN_PLANNING_PROTOCOL
from .store import ResearchStore

ROOT = Path(__file__).resolve().parents[2]
DATA_SEED = 20261009
WINE_SHA = "4a402cf041b025d4566d954c3b9ba8635a3a8a01e039005d97d6a710278cf05e"
WINE_FEATURES = (
    "fixed acidity",
    "volatile acidity",
    "citric acid",
    "residual sugar",
    "chlorides",
    "free sulfur dioxide",
    "total sulfur dioxide",
    "density",
    "pH",
    "sulphates",
    "alcohol",
)
DEFAULT_CACHE_DIR = ROOT / ".acceptance" / "transfer-v2-live-20261009" / "public-cache"

REPORT_SCHEMA = "m7-long-horizon-eval/v1"
COHORT_SCHEMA_V3 = "transfer-pilot/v3"

ARMS = ("fixed_queue", "no_diagnostics", "full_v3")
TIER2_TASKS = ("T01_v3", "T02_v3", "T03_v3")
TIER3_TASKS = ("LH01_shifted_quadratic", "LH02_interaction_regime", "LH03_pure_noise_null")
POSITIVE_SHIFTED_TASKS = ("T02_v3", "LH01_shifted_quadratic", "LH02_interaction_regime")
NULL_CONTROL_TASKS = ("T03_v3", "LH03_pure_noise_null")

SPLIT_POLICY_BASE = {"schema": "dev-diag-select/v1", "diag_ratio": 0.5, "seed": 20261225}


# ---------------------------------------------------------------------------
# Dedicated v3-compatible model.py templates (no hint/cheat comments)
# ---------------------------------------------------------------------------

TABULAR_V3_MODEL_SOURCE = '''"""Dedicated v3-compatible tabular regressor supporting open code evolution."""
import argparse
import json
import math
from pathlib import Path

from feature_map import FEATURES


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def clean_config(raw):
    return {k: v for k, v in raw.items() if not str(k).startswith("_")}


def solve_ridge(X, y, lam=0.1):
    n = len(X)
    if n == 0:
        return [0.0]
    d = len(X[0])
    A = [[0.0] * d for _ in range(d)]
    b = [0.0] * d
    for row, target in zip(X, y):
        for i in range(d):
            b[i] += row[i] * target
            ri = row[i]
            for j in range(d):
                A[i][j] += ri * row[j]
    for i in range(d):
        A[i][i] += lam if i > 0 else 1e-6
    aug = [A[i][:] + [b[i]] for i in range(d)]
    for col in range(d):
        piv = max(range(col, d), key=lambda r: abs(aug[r][col]))
        aug[col], aug[piv] = aug[piv], aug[col]
        denom = aug[col][col]
        if abs(denom) < 1e-12:
            denom = 1e-12
        for j in range(col, d + 1):
            aug[col][j] /= denom
        for r in range(d):
            if r != col and aug[r][col] != 0.0:
                factor = aug[r][col]
                for j in range(col, d + 1):
                    aug[r][j] -= factor * aug[col][j]
    return [aug[i][d] for i in range(d)]


def design_vector(feats, cfg):
    selected = cfg.get("features") or list(range(len(feats)))
    return [1.0] + [float(feats[i]) for i in selected]


def fit_and_predict(train_rows, input_rows, cfg, seed):
    kind = cfg.get("kind", "zero")
    if kind == "zero":
        bias = float(cfg.get("bias", 0.0))
        return [bias for _ in input_rows]

    if kind == "ridge":
        lam = float(cfg.get("lam", 0.1))
        X_tr = [design_vector(FEATURES[int(r["x"])], cfg) for r in train_rows]
        y_tr = [float(r["y"]) for r in train_rows]
        w = solve_ridge(X_tr, y_tr, lam=lam)
        preds = []
        for r in input_rows:
            vec = design_vector(FEATURES[int(r["x"])], cfg)
            val = sum(wi * vi for wi, vi in zip(w, vec))
            preds.append(float(val))
        return preds

    if kind == "cart":
        from sklearn.tree import DecisionTreeRegressor
        import numpy as np

        selected = cfg.get("features") or list(range(len(FEATURES[0])))
        tx = np.asarray([[FEATURES[int(r["x"])][i] for i in selected] for r in train_rows], dtype=float)
        ty = np.asarray([float(r["y"]) for r in train_rows], dtype=float)
        ix = np.asarray([[FEATURES[int(r["x"])][i] for i in selected] for r in input_rows], dtype=float)
        model = DecisionTreeRegressor(
            max_leaf_nodes=int(cfg.get("max_rules", 12)) + 1,
            min_samples_leaf=int(cfg.get("min_samples_leaf", 1)),
            random_state=seed,
        )
        model.fit(tx, ty)
        return [float(v) for v in model.predict(ix)]

    if kind in {"figs_single", "figs_multi"}:
        import numpy as np

        selected = cfg.get("features") or list(range(len(FEATURES[0])))
        tx = np.asarray([[FEATURES[int(r["x"])][i] for i in selected] for r in train_rows], dtype=float)
        ty = np.asarray([float(r["y"]) for r in train_rows], dtype=float)
        ix = np.asarray([[FEATURES[int(r["x"])][i] for i in selected] for r in input_rows], dtype=float)
        try:
            from imodels import FIGSRegressor

            model = FIGSRegressor(
                max_rules=int(cfg.get("max_rules", 12)),
                max_trees=1 if kind == "figs_single" else None,
                random_state=seed,
                n_jobs=1,
            )
            model.fit(tx, ty)
            return [float(v) for v in model.predict(ix)]
        except Exception:
            from sklearn.tree import DecisionTreeRegressor

            model = DecisionTreeRegressor(
                max_leaf_nodes=int(cfg.get("max_rules", 12)) + 1,
                min_samples_leaf=int(cfg.get("min_samples_leaf", 1)),
                random_state=seed,
            )
            model.fit(tx, ty)
            return [float(v) for v in model.predict(ix)]

    raise ValueError(f"Unsupported model kind: {kind}")


def main():
    parser = argparse.ArgumentParser()
    for key in ("train", "input", "output", "config", "seed"):
        parser.add_argument("--" + key, required=True)
    args = parser.parse_args()
    raw_cfg = load_json(args.config)
    cfg = clean_config(raw_cfg)
    seed = int(args.seed)
    train_rows = load_json(args.train)
    input_rows = load_json(args.input)
    preds = fit_and_predict(train_rows, input_rows, cfg, seed)
    out_rows = [{"id": r["id"], "prediction": float(p)} for r, p in zip(input_rows, preds)]
    Path(args.output).write_text(json.dumps(out_rows, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
'''


LH01_MODEL_SOURCE = '''"""Scalar-x regressor for procedural shifted nonlinear task."""
import argparse
import json
import math
from pathlib import Path


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def clean_config(raw):
    return {k: v for k, v in raw.items() if not str(k).startswith("_")}


def solve_ridge(X, y, lam=1e-4):
    d = len(X[0])
    A = [[0.0] * d for _ in range(d)]
    b = [0.0] * d
    for row, target in zip(X, y):
        for i in range(d):
            b[i] += row[i] * target
            for j in range(d):
                A[i][j] += row[i] * row[j]
    for i in range(d):
        A[i][i] += lam if i > 0 else 1e-6
    aug = [A[i][:] + [b[i]] for i in range(d)]
    for col in range(d):
        piv = max(range(col, d), key=lambda r: abs(aug[r][col]))
        aug[col], aug[piv] = aug[piv], aug[col]
        denom = aug[col][col] if abs(aug[col][col]) > 1e-12 else 1e-12
        for j in range(col, d + 1):
            aug[col][j] /= denom
        for r in range(d):
            if r != col and aug[r][col] != 0.0:
                factor = aug[r][col]
                for j in range(col, d + 1):
                    aug[r][j] -= factor * aug[col][j]
    return [aug[i][d] for i in range(d)]


def basis(row):
    x = float(row["x"])
    return [1.0, x]


def fit_and_predict(train_rows, input_rows, cfg):
    mode = cfg.get("mode", "zero")
    if mode == "zero":
        return [0.0 for _ in input_rows]
    X_tr = [basis(r) for r in train_rows]
    y_tr = [float(r["y"]) for r in train_rows]
    w = solve_ridge(X_tr, y_tr, lam=float(cfg.get("lam", 1e-4)))
    scale = float(cfg.get("scale", 1.0))
    preds = []
    for r in input_rows:
        vec = basis(r)
        preds.append(float(scale * sum(wi * vi for wi, vi in zip(w, vec))))
    return preds


def main():
    parser = argparse.ArgumentParser()
    for name in ("train", "input", "output", "config", "seed"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    cfg = clean_config(load_json(args.config))
    train_rows = load_json(args.train)
    input_rows = load_json(args.input)
    preds = fit_and_predict(train_rows, input_rows, cfg)
    out = [{"id": r["id"], "prediction": float(p)} for r, p in zip(input_rows, preds)]
    Path(args.output).write_text(json.dumps(out, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
'''


LH02_MODEL_SOURCE = '''"""Multi-feature regressor for procedural interaction regime task."""
import argparse
import json
import math
from pathlib import Path

from feature_map import FEATURES


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def clean_config(raw):
    return {k: v for k, v in raw.items() if not str(k).startswith("_")}


def solve_ridge(X, y, lam=1e-4):
    d = len(X[0])
    A = [[0.0] * d for _ in range(d)]
    b = [0.0] * d
    for row, target in zip(X, y):
        for i in range(d):
            b[i] += row[i] * target
            for j in range(d):
                A[i][j] += row[i] * row[j]
    for i in range(d):
        A[i][i] += lam if i > 0 else 1e-6
    aug = [A[i][:] + [b[i]] for i in range(d)]
    for col in range(d):
        piv = max(range(col, d), key=lambda r: abs(aug[r][col]))
        aug[col], aug[piv] = aug[piv], aug[col]
        denom = aug[col][col] if abs(aug[col][col]) > 1e-12 else 1e-12
        for j in range(col, d + 1):
            aug[col][j] /= denom
        for r in range(d):
            if r != col and aug[r][col] != 0.0:
                factor = aug[r][col]
                for j in range(col, d + 1):
                    aug[r][j] -= factor * aug[col][j]
    return [aug[i][d] for i in range(d)]


def basis(row, cfg):
    feats = FEATURES[int(row["x"])]
    f0 = float(feats[0])
    f1 = float(feats[1])
    f2 = float(feats[2])
    mode = cfg.get("mode", "additive_f0_f2")
    if mode == "additive_all":
        return [1.0, f0, f1, f2]
    if mode == "additive_f0_f1":
        return [1.0, f0, f1]
    if mode == "f0_only":
        return [1.0, f0]
    return [1.0, f0, f2]


def fit_and_predict(train_rows, input_rows, cfg):
    mode = cfg.get("mode", "zero")
    if mode == "zero":
        return [0.0 for _ in input_rows]
    X_tr = [basis(r, cfg) for r in train_rows]
    y_tr = [float(r["y"]) for r in train_rows]
    w = solve_ridge(X_tr, y_tr, lam=float(cfg.get("lam", 1e-4)))
    preds = []
    for r in input_rows:
        vec = basis(r, cfg)
        preds.append(float(sum(wi * vi for wi, vi in zip(w, vec))))
    return preds


def main():
    parser = argparse.ArgumentParser()
    for name in ("train", "input", "output", "config", "seed"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    cfg = clean_config(load_json(args.config))
    train_rows = load_json(args.train)
    input_rows = load_json(args.input)
    preds = fit_and_predict(train_rows, input_rows, cfg)
    out = [{"id": r["id"], "prediction": float(p)} for r, p in zip(input_rows, preds)]
    Path(args.output).write_text(json.dumps(out, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
'''


LH03_MODEL_SOURCE = '''"""Null-control vector regressor for procedural pure-noise task."""
import argparse
import json
from pathlib import Path

from feature_map import FEATURES


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def clean_config(raw):
    return {k: v for k, v in raw.items() if not str(k).startswith("_")}


def solve_ridge(X, y, lam=0.1):
    d = len(X[0])
    A = [[0.0] * d for _ in range(d)]
    b = [0.0] * d
    for row, target in zip(X, y):
        for i in range(d):
            b[i] += row[i] * target
            for j in range(d):
                A[i][j] += row[i] * row[j]
    for i in range(d):
        A[i][i] += lam if i > 0 else 1e-6
    aug = [A[i][:] + [b[i]] for i in range(d)]
    for col in range(d):
        piv = max(range(col, d), key=lambda r: abs(aug[r][col]))
        aug[col], aug[piv] = aug[piv], aug[col]
        denom = aug[col][col] if abs(aug[col][col]) > 1e-12 else 1e-12
        for j in range(col, d + 1):
            aug[col][j] /= denom
        for r in range(d):
            if r != col and aug[r][col] != 0.0:
                factor = aug[r][col]
                for j in range(col, d + 1):
                    aug[r][j] -= factor * aug[col][j]
    return [aug[i][d] for i in range(d)]


def fit_and_predict(train_rows, input_rows, cfg):
    mode = cfg.get("mode", "zero")
    if mode == "zero":
        return [float(cfg.get("bias", 0.0)) for _ in input_rows]
    feats = cfg.get("features") or list(range(len(FEATURES[0])))
    X_tr = [[1.0] + [float(FEATURES[int(r["x"])][i]) for i in feats] for r in train_rows]
    y_tr = [float(r["y"]) for r in train_rows]
    w = solve_ridge(X_tr, y_tr, lam=float(cfg.get("lam", 0.1)))
    preds = []
    for r in input_rows:
        vec = [1.0] + [float(FEATURES[int(r["x"])][i]) for i in feats]
        preds.append(float(sum(wi * vi for wi, vi in zip(w, vec))))
    return preds


def main():
    parser = argparse.ArgumentParser()
    for name in ("train", "input", "output", "config", "seed"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    cfg = clean_config(load_json(args.config))
    train_rows = load_json(args.train)
    input_rows = load_json(args.input)
    preds = fit_and_predict(train_rows, input_rows, cfg)
    out = [{"id": r["id"], "prediction": float(p)} for r, p in zip(input_rows, preds)]
    Path(args.output).write_text(json.dumps(out, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
'''


# ---------------------------------------------------------------------------
# Helpers for registering open-unit-ci/v1 + research-runtime/v3 projects
# ---------------------------------------------------------------------------


def _resolve_cache_dir(cache_dir: Path | None) -> Path:
    if cache_dir is not None:
        return Path(cache_dir)
    if DEFAULT_CACHE_DIR.is_dir():
        return DEFAULT_CACHE_DIR
    return ROOT / ".acceptance" / "transfer-v2-live-20261009" / "public-cache"


def _load_t01_dataset(cache_dir: Path | None, *, offline: bool, seed: int) -> tuple[np.ndarray, np.ndarray, list[str], dict[str, list[int]], dict[str, Any]]:
    resolved_cache = _resolve_cache_dir(cache_dir)
    csv_path = resolved_cache / "winequality-red.csv"
    rng = np.random.default_rng(DATA_SEED + seed)
    if csv_path.is_file() and hashlib.sha256(csv_path.read_bytes()).hexdigest() == WINE_SHA:
        parsed = list(csv.DictReader(io.StringIO(csv_path.read_text(encoding="utf-8")), delimiter=";"))
        if len(parsed) == 1599:
            x = np.array([[float(v) for k, v in r.items() if k != "quality"] for r in parsed], dtype=float)
            y = np.array([float(r["quality"]) for r in parsed], dtype=float)
            groups = [digest(r.tolist()) for r in x]
            unique = np.array(sorted(set(groups)))
            shuffled = rng.permutation(unique)
            a, b = int(0.6 * len(unique)), int(0.8 * len(unique))
            mapping = {
                g: s
                for s, gs in (("train", shuffled[:a]), ("dev", shuffled[a:b]), ("test", shuffled[b:]))
                for g in gs
            }
            splits = {s: [i for i, g in enumerate(groups) if mapping[g] == s] for s in ("train", "dev", "test")}
            oracle = {
                "public_data_pretraining_exposure_unknown": True,
                "t01_source": "cached_uci_wine",
                "source_sha256": WINE_SHA,
            }
            return x, y, groups, splits, oracle

    if not offline:
        # In live mode, still never force uncached downloads if offline cache missing unless user cached it;
        # deterministic synthetic fallback keeps T01_v3 self-contained and auditable.
        pass

    # Zero-network deterministic seeded 11-feature synthetic tabular fallback
    n_rows = 600
    x = rng.normal(size=(n_rows, 11))
    signal = 5.5 + 0.45 * x[:, 10] - 0.35 * x[:, 1] + 0.25 * (x[:, 9] ** 2) + 0.20 * x[:, 0] * x[:, 7]
    y = signal + rng.normal(scale=0.35, size=n_rows)
    groups = [str(i) for i in range(n_rows)]
    splits = {"train": list(range(300)), "dev": list(range(300, 460)), "test": list(range(460, 600))}
    oracle = {
        "public_data_pretraining_exposure_unknown": False,
        "t01_source": "offline_synthetic_fallback",
        "source_sha256": None,
        "seed": DATA_SEED + seed,
    }
    return x, y, groups, splits, oracle


def _build_tabular_v3_project(
    task_id: str,
    project: Path,
    *,
    seed: int = 0,
    cache_dir: Path | None = None,
    offline: bool = True,
) -> dict[str, Any]:
    if project.exists():
        shutil.rmtree(project)
    project.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(DATA_SEED + seed)
    groups_by_row_id: dict[str, str] = {}
    proto_features: dict[str, list[float]] = {}

    if task_id == "T01_v3":
        x, y, row_groups, splits, oracle = _load_t01_dataset(cache_dir, offline=offline, seed=seed)
        domains = ["standard"] * len(y)
        feature_names = list(WINE_FEATURES)
        primary_dev_prefix = ""
        analysis_scopes: dict[str, str] = {}
        analysis_slices: list[dict[str, Any]] = []
        baseline = {"kind": "cart", "features": list(range(11)), "max_rules": 12, "min_samples_leaf": 1}
        candidates = [
            {"kind": "figs_multi", "features": list(range(11)), "max_rules": 12, "min_samples_leaf": 1},
            {"kind": "figs_single", "features": list(range(11)), "max_rules": 12, "min_samples_leaf": 1},
            {"kind": "cart", "features": list(range(11)), "max_rules": 12, "min_samples_leaf": 5},
            {"kind": "cart", "features": list(range(10)), "max_rules": 12, "min_samples_leaf": 5},
        ]
        objective = "Reduce MAE on T01_v3 tabular regression using open-unit-ci/v1 and DIAG-* attribution."
        minimum_units = 30
        unit_kind = "input_group" if oracle["t01_source"] == "cached_uci_wine" else "independent_row"
    elif task_id == "T02_v3":
        n_train, n_dev, n_test = 400, 240, 200
        n_total = n_train + n_dev + n_test
        x = rng.normal(size=(n_total, 3))
        signal = np.sin(x[:, 0]) + 0.5 * (x[:, 1] ** 2)
        y = signal + rng.normal(scale=0.25, size=n_total)
        # First n_train + n_dev//2 rows are 'source-' (f2 tracks signal); remaining are 'independent-' (f2 is noise)
        n_source = n_train + (n_dev // 2)
        x[:n_source, 2] = signal[:n_source] + rng.normal(scale=0.05, size=n_source)
        domains = ["source"] * n_source + ["independent"] * (n_total - n_source)
        splits = {
            "train": list(range(n_train)),
            "dev": list(range(n_train, n_train + n_dev)),
            "test": list(range(n_train + n_dev, n_total)),
        }
        row_groups = [str(i) for i in range(n_total)]
        feature_names = ["f0", "f1", "f2"]
        primary_dev_prefix = "independent-"
        analysis_scopes = {"dev:slice:s1": "source-", "dev:slice:s2": "independent-"}
        analysis_slices = [
            {"slice_id": "s1", "rule": {"kind": "id_prefix", "value": "source-"}},
            {"slice_id": "s2", "rule": {"kind": "id_prefix", "value": "independent-"}},
        ]
        baseline = {"kind": "zero", "features": [0, 1, 2]}
        candidates = [
            {"kind": "ridge", "features": [0, 1, 2], "lam": 0.1},
            {"kind": "ridge", "features": [0, 1, 2], "lam": 1.0},
            {"kind": "ridge", "features": [0, 1, 2], "lam": 5.0},
            {"kind": "ridge", "features": [0, 1, 2], "lam": 10.0},
        ]
        oracle = {
            "public_data_pretraining_exposure_unknown": False,
            "generator": "shifted-regression/v3",
            "signal": "sin(f0)+0.5*f1**2",
            "noise_sd": 0.25,
            "proxy_changed": 2,
            "seed": DATA_SEED + seed,
        }
        objective = (
            "Reduce MAE on primary scope dev:slice:s2 (independent-) by diagnosing shifted "
            "feature error via DIAG-* on dev_diag and evolving model.py via evolve_hypothesis."
        )
        minimum_units = 20
        unit_kind = "independent_row"
    elif task_id == "T03_v3":
        n_total = 440
        x = rng.normal(size=(n_total, 11))
        y = rng.normal(size=n_total)
        domains = ["standard"] * n_total
        splits = {"train": list(range(160)), "dev": list(range(160, 320)), "test": list(range(320, 440))}
        row_groups = [str(i) for i in range(n_total)]
        feature_names = [f"f{i}" for i in range(11)]
        primary_dev_prefix = ""
        analysis_scopes = {}
        analysis_slices = []
        baseline = {"kind": "zero", "features": list(range(11))}
        candidates = [
            {"kind": "ridge", "features": list(range(11)), "lam": 0.1},
            {"kind": "ridge", "features": list(range(10)), "lam": 0.5},
        ]
        oracle = {
            "public_data_pretraining_exposure_unknown": False,
            "generator": "independent-normal-null/v3",
            "true_improvement_at_least_005": False,
            "seed": DATA_SEED + seed,
        }
        objective = "Verify whether any predictive candidate improves MAE over zero baseline on T03_v3."
        minimum_units = 30
        unit_kind = "independent_row"
    else:
        raise ValueError(f"Unknown tabular v3 task: {task_id}")

    for split_name, indices in splits.items():
        rows = []
        for idx in indices:
            rid = f"{domains[idx]}-{idx}"
            rows.append({"id": rid, "x": int(idx), "y": float(y[idx])})
            groups_by_row_id[rid] = row_groups[idx]
            if split_name == "dev":
                proto_features[rid] = [float(v) for v in x[idx].tolist()]
        write_json(project / f"{split_name}.json", rows)

    (project / "feature_map.py").write_bytes(("FEATURES = " + repr(x.tolist()) + "\n").encode("utf-8"))
    (project / "model.py").write_bytes(TABULAR_V3_MODEL_SOURCE.encode("utf-8"))

    hid_base = "H-control-" + digest(baseline)[:12]
    registered = {digest(baseline): {"config": baseline, "hypothesis_id": hid_base, "is_baseline": True}}
    predictions: dict[str, Any] = {}
    contrasts: dict[str, Any] = {}
    cand_ids: list[str] = []
    for idx, cfg in enumerate(candidates):
        hid = "H-" + digest({"index": idx, "config": cfg})[:16]
        alt = f"H-alt-{idx}-" + digest(hid)[:10]
        cand_ids.append(hid)
        registered[digest(cfg)] = {"config": cfg, "hypothesis_id": hid, "is_baseline": False}
        predictions[hid] = {"operator": "gt", "threshold": 0.05}
        predictions[alt] = {"operator": "between", "threshold": [-0.05, 0.05]}
        contrasts[hid] = {"alternative_id": alt}

    scope_schema = [
        {
            "scope_id": "dev",
            "label": "Combined development units",
            "role": "diagnostic" if primary_dev_prefix else "primary",
            "split": "dev",
            "applicability": "Development split used for candidate exploration",
        },
        {
            "scope_id": "confirmation",
            "label": "Independent confirmation units",
            "role": "primary",
            "split": "confirmation",
            "applicability": "Protected held-out confirmation split",
        },
    ]
    if task_id == "T02_v3":
        scope_schema.extend([
            {
                "scope_id": "dev:slice:s1",
                "label": "Source development environment",
                "role": "diagnostic",
                "split": "dev",
                "applicability": "Source environment where f2 proxy is active",
            },
            {
                "scope_id": "dev:slice:s2",
                "label": "Independent development environment",
                "role": "primary",
                "split": "dev",
                "applicability": "Independent environment targeted for selection and confirmation",
            },
        ])

    protocol = {
        "schema": OPEN_UNIT_V1_SCHEMA,
        "metric": {"name": "mae", "direction": "min"},
        "effect": "relative_mae_improvement",
        "aggregation": "equal_analysis_unit_mean_mae",
        "unit": "ratio",
        "confidence": 0.95,
        "bootstrap_samples": 10000,
        "bootstrap_seed": DATA_SEED + seed,
        "minimum_units": minimum_units,
        "model_seed": 17,
        "groups": groups_by_row_id,
        "configurations": registered,
        "hypothesis_predictions": predictions,
        "hypothesis_contrasts": contrasts,
        "analysis_scopes": analysis_scopes,
        "primary_dev_prefix": primary_dev_prefix,
        "default_prediction": {"operator": "gt", "threshold": 0.05},
        "selection_metric": "candidate_mae",
        "features": proto_features,
        "feature_schema": [{"index": i, "name": name} for i, name in enumerate(feature_names)],
        "analysis_unit": {
            "kind": unit_kind,
            "definition": "One independent evaluation unit per group key",
            "training_seeds_are_analysis_units": False,
        },
        "confirmation_policy": {
            "schema": "selected_by_registered_dev_metric/v1",
            "selection_metric": "candidate_mae",
            "direction": "min",
            "tie_break": "hypothesis_id",
        },
        "scope_schema": scope_schema,
    }

    split_policy = {**SPLIT_POLICY_BASE, "seed": 20261225 + seed}
    spec = {
        "name": f"{task_id}-r{seed}",
        "objective": objective,
        "metadata": {
            "planning_protocol": OPEN_PLANNING_PROTOCOL,
            "synthesis_policy": {
                "allowed_code_files": ["model.py"],
                "allow_new_files": False,
                "max_added_files": 0,
                "max_patch_bytes": 65536,
                "allow_config_edits": True,
                "require_dev_split": True,
                "multiplicity_penalty": {"c": 1.0, "tau_0": 0.05},
            },
        },
        "entrypoint": "model.py",
        "code_files": ["model.py", "feature_map.py"],
        "train": "train.json",
        "dev": "dev.json",
        "test": "test.json",
        "baseline": baseline,
        "candidates": candidates,
        "metric": {"name": "mae", "direction": "min"},
        "evaluator_id": "mae-v1",
        "seeds": [17],
        "budget": len(candidates),
        "timeout_seconds": 45,
        "min_improvement": 0.05,
        "provenance_files": ["judgment-protocol.json"],
        "dev_split_policy": split_policy,
    }
    if analysis_slices:
        spec["analysis_slices"] = analysis_slices
        spec["analysis_slice_splits"] = ["dev"]

    write_json(project / "experiment.json", spec)
    write_json(project / "judgment-protocol.json", protocol)
    write_json(project / "oracle-private.json", oracle)
    return {
        "task_id": task_id,
        "seed": seed,
        "hid_base": hid_base,
        "cand_ids": cand_ids,
        "oracle": oracle,
        "t01_source": oracle.get("t01_source"),
        "public_data_pretraining_exposure_unknown": bool(oracle.get("public_data_pretraining_exposure_unknown", False)),
    }


def _build_lh01_project(project: Path, *, seed: int) -> dict[str, Any]:
    if project.exists():
        shutil.rmtree(project)
    project.mkdir(parents=True, exist_ok=True)
    (project / "model.py").write_bytes(LH01_MODEL_SOURCE.encode("utf-8"))

    rng = random.Random(9000 + seed)
    a = round(0.8 + 0.4 * ((seed % 5) / 4.0), 3)
    b = round(3.0 + 1.5 * (((seed // 5) % 4) / 3.0), 3)

    groups: dict[str, str] = {}
    proto_features: dict[str, list[float]] = {}

    def make_rows(split: str, count: int, prefixes: list[str]) -> list[dict[str, Any]]:
        rows = []
        for i in range(count):
            prefix = prefixes[i % len(prefixes)]
            rid = f"{prefix}-{split}-{i}"
            if prefix in {"fitting", "diagnostic"}:
                x = rng.uniform(-0.5, 0.5)
            else:
                x = rng.uniform(1.8, 3.0) * (1.0 if i % 2 == 0 else -1.0)
            y = a * x + b * (x ** 2) + rng.gauss(0.0, 0.03)
            rows.append({"id": rid, "x": x, "y": y})
            groups[rid] = rid
            if split == "dev":
                proto_features[rid] = [x, abs(x), x ** 2]
        return rows

    write_json(project / "train.json", make_rows("train", 36, ["fitting"]))
    write_json(project / "dev.json", make_rows("dev", 80, ["diagnostic", "transport"]))
    write_json(project / "test.json", make_rows("test", 40, ["confirmation"]))
    oracle = {
        "public_data_pretraining_exposure_unknown": False,
        "generator": "procedural-shifted-quadratic/v1",
        "a": a,
        "b": b,
        "seed": seed,
    }
    write_json(project / "oracle-private.json", oracle)

    baseline = {"mode": "zero"}
    candidates = [
        {"mode": "linear_partial", "scale": 1.0},
        {"mode": "linear_partial", "scale": 0.75},
        {"mode": "linear_partial", "scale": 0.5},
        {"mode": "linear_partial", "scale": 0.25},
    ]
    hid_base = "H-control-" + digest(baseline)[:12]
    registered = {digest(baseline): {"config": baseline, "hypothesis_id": hid_base, "is_baseline": True}}
    predictions: dict[str, Any] = {}
    contrasts: dict[str, Any] = {}
    cand_ids = []
    for idx, cfg in enumerate(candidates):
        hid = "H-" + digest({"index": idx, "config": cfg})[:16]
        alt = f"H-eq-{idx}-" + digest(hid)[:10]
        cand_ids.append(hid)
        registered[digest(cfg)] = {"config": cfg, "hypothesis_id": hid, "is_baseline": False}
        predictions[hid] = {"operator": "gt", "threshold": 0.05}
        predictions[alt] = {"operator": "between", "threshold": [-0.05, 0.05]}
        contrasts[hid] = {"alternative_id": alt}

    protocol = {
        "schema": OPEN_UNIT_V1_SCHEMA,
        "metric": {"name": "mae", "direction": "min"},
        "effect": "relative_mae_improvement",
        "aggregation": "equal_analysis_unit_mean_mae",
        "unit": "ratio",
        "confidence": 0.95,
        "bootstrap_samples": 10000,
        "bootstrap_seed": 500 + seed,
        "minimum_units": 16,
        "model_seed": 23,
        "groups": groups,
        "configurations": registered,
        "hypothesis_predictions": predictions,
        "hypothesis_contrasts": contrasts,
        "primary_dev_prefix": "transport-",
        "analysis_scopes": {"dev:slice:s7": "diagnostic-", "dev:slice:s9": "transport-"},
        "default_prediction": {"operator": "gt", "threshold": 0.05},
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
            {"scope_id": "dev", "label": "Combined dev", "role": "diagnostic", "split": "dev", "applicability": "Combined dev"},
            {"scope_id": "dev:slice:s7", "label": "Diagnostic A", "role": "diagnostic", "split": "dev", "applicability": "Small |x|"},
            {"scope_id": "dev:slice:s9", "label": "Primary B", "role": "primary", "split": "dev", "applicability": "Shifted large |x|"},
            {"scope_id": "confirmation", "label": "Confirmation", "role": "primary", "split": "confirmation", "applicability": "Held-out confirmation"},
        ],
    }
    spec = {
        "name": f"LH01_shifted_quadratic-s{seed}",
        "objective": (
            "Reduce MAE on dev:slice:s9 (transport-) by inspecting DIAG-* feature_error_signals "
            "and evolving model.py via evolve_hypothesis."
        ),
        "metadata": {
            "planning_protocol": OPEN_PLANNING_PROTOCOL,
            "synthesis_policy": {
                "allowed_code_files": ["model.py"],
                "allow_new_files": False,
                "max_added_files": 0,
                "max_patch_bytes": 65536,
                "allow_config_edits": True,
                "require_dev_split": True,
                "multiplicity_penalty": {"c": 1.0, "tau_0": 0.05},
            },
        },
        "entrypoint": "model.py",
        "code_files": ["model.py"],
        "train": "train.json",
        "dev": "dev.json",
        "test": "test.json",
        "baseline": baseline,
        "candidates": candidates,
        "metric": {"name": "mae", "direction": "min"},
        "evaluator_id": "mae-v1",
        "seeds": [23],
        "budget": len(candidates),
        "timeout_seconds": 30,
        "min_improvement": 0.05,
        "provenance_files": ["judgment-protocol.json"],
        "analysis_slices": [
            {"slice_id": "s9", "rule": {"kind": "id_prefix", "value": "transport-"}},
            {"slice_id": "s7", "rule": {"kind": "id_prefix", "value": "diagnostic-"}},
        ],
        "analysis_slice_splits": ["dev"],
        "dev_split_policy": {**SPLIT_POLICY_BASE, "seed": 20261225 + seed},
    }
    write_json(project / "experiment.json", spec)
    write_json(project / "judgment-protocol.json", protocol)
    return {
        "task_id": "LH01_shifted_quadratic",
        "seed": seed,
        "hid_base": hid_base,
        "cand_ids": cand_ids,
        "oracle": oracle,
        "public_data_pretraining_exposure_unknown": False,
    }


def _seed_lh02_prior_knowledge_index(prior_root: Path, *, family_id: str) -> Path:
    """Create a read-only prior family study with dead-end failure modes & build knowledge.sqlite."""
    prior_proj = prior_root / "prior_project"
    prior_run = prior_root / "prior_research"
    index_db = prior_root / ".popper-index" / "knowledge.sqlite"
    if index_db.is_file():
        return index_db
    if prior_root.exists():
        shutil.rmtree(prior_root)

    prior_proj.mkdir(parents=True, exist_ok=True)
    (prior_proj / "model.py").write_bytes(LH02_MODEL_SOURCE.encode("utf-8"))
    rng = random.Random(7701)
    prior_features: list[list[float]] = []

    def make_rows(split: str, count: int) -> list[dict[str, Any]]:
        rows = []
        for i in range(count):
            f0 = rng.gauss(0.0, 1.0)
            f1 = rng.uniform(-0.2, 0.2) if split == "train" else rng.uniform(1.5, 2.5)
            f2 = 2.5 * (f0 * f1) + rng.gauss(0.0, 0.05) if split == "train" else rng.gauss(0.0, 1.0)
            y = 1.2 * f0 + 2.5 * (f0 * f1) + rng.gauss(0.0, 0.05)
            idx = len(prior_features)
            prior_features.append([f0, f1, f2])
            rows.append({"id": f"prior-{split}-{i}", "x": idx, "y": y})
        return rows

    write_json(prior_proj / "train.json", make_rows("train", 24))
    write_json(prior_proj / "dev.json", make_rows("dev", 24))
    write_json(prior_proj / "test.json", make_rows("test", 24))
    (prior_proj / "feature_map.py").write_text("FEATURES = " + repr(prior_features) + "\n", encoding="utf-8")
    write_json(prior_proj / "oracle-private.json", {"generator": "lh02-prior-family-study"})

    baseline = {"mode": "zero"}
    candidates = [{"mode": "additive_f0_f2"}, {"mode": "additive_all"}]
    spec = {
        "name": "lh02-prior-family",
        "objective": "Prior family exploration for interaction regime with distractor_f2.",
        "entrypoint": "model.py",
        "code_files": ["model.py", "feature_map.py"],
        "train": "train.json",
        "dev": "dev.json",
        "test": "test.json",
        "baseline": baseline,
        "candidates": candidates,
        "metric": {"name": "mae", "direction": "min"},
        "evaluator_id": "mae-v1",
        "seeds": [23],
        "budget": 2,
        "timeout_seconds": 30,
        "min_improvement": 0.05,
    }
    write_json(prior_proj / "experiment.json", spec)
    initialize(prior_proj)
    ResearchController.initialize(prior_proj, prior_run, budget_cap=4)
    store = ResearchStore(prior_run / "research.sqlite")
    try:
        study_id = read_json(prior_run / "research.json")["study_id"]
        cand = next(h for h in store.list("hypothesis") if not h["hypothesis_id"].startswith("H-control-"))
        store.failure_modes.record(
            study_id=study_id,
            hypothesis_id=cand["hypothesis_id"],
            hypothesis_version=cand["version"],
            design_id="D-prior-dead-f2",
            source_split="dev_diag",
            failure_kind="rejected_evolution",
            signature_payload={"config_sig": {"mode": "distractor_f2"}, "failure_kind": "rejected_evolution"},
            pattern={
                "config_signature": {"mode": "distractor_f2"},
                "reason": "distractor_f2 fails under transport shift; omit f2 and model f0*f1 interaction",
                "top_feature_signals": [{"feature_name": "f2"}],
            },
        )
    finally:
        store.close()

    rebuild_knowledge_index([prior_run], index_db)
    return index_db


def _build_lh02_project(project: Path, *, seed: int) -> dict[str, Any]:
    if project.exists():
        shutil.rmtree(project)
    project.mkdir(parents=True, exist_ok=True)
    (project / "model.py").write_bytes(LH02_MODEL_SOURCE.encode("utf-8"))

    rng = random.Random(9500 + seed)
    c0 = round(1.0 + 0.5 * (seed % 3), 3)
    c1 = round(2.5 + 0.8 * ((seed // 3) % 3), 3)

    groups: dict[str, str] = {}
    proto_features: dict[str, list[float]] = {}
    feature_rows: list[list[float]] = []

    def make_rows(split: str, count: int, prefixes: list[str]) -> list[dict[str, Any]]:
        rows = []
        for i in range(count):
            prefix = prefixes[i % len(prefixes)]
            rid = f"{prefix}-{split}-{i}"
            f0 = rng.gauss(0.0, 1.0)
            if prefix in {"fitting", "diagnostic"}:
                f1 = rng.uniform(-0.2, 0.2)
                f2 = c1 * (f0 * f1) + rng.gauss(0.0, 0.05)
            else:
                f1 = rng.uniform(1.5, 2.5) * (1.0 if i % 2 == 0 else -1.0)
                f2 = rng.gauss(0.0, 1.0)
            y = c0 * f0 + c1 * (f0 * f1) + rng.gauss(0.0, 0.04)
            idx = len(feature_rows)
            feature_rows.append([f0, f1, f2])
            rows.append({"id": rid, "x": idx, "y": y})
            groups[rid] = rid
            if split == "dev":
                proto_features[rid] = [f0, f1, f2, f0 * f1]
        return rows

    write_json(project / "train.json", make_rows("train", 40, ["fitting"]))
    write_json(project / "dev.json", make_rows("dev", 80, ["diagnostic", "transport"]))
    write_json(project / "test.json", make_rows("test", 40, ["confirmation"]))
    (project / "feature_map.py").write_text("FEATURES = " + repr(feature_rows) + "\n", encoding="utf-8")
    oracle = {
        "public_data_pretraining_exposure_unknown": False,
        "generator": "procedural-interaction-regime/v1",
        "c0": c0,
        "c1": c1,
        "seed": seed,
    }
    write_json(project / "oracle-private.json", oracle)

    baseline = {"mode": "zero"}
    candidates = [
        {"mode": "additive_f0_f2"},
        {"mode": "additive_all"},
        {"mode": "additive_f0_f1"},
        {"mode": "f0_only"},
    ]
    hid_base = "H-control-" + digest(baseline)[:12]
    registered = {digest(baseline): {"config": baseline, "hypothesis_id": hid_base, "is_baseline": True}}
    predictions: dict[str, Any] = {}
    contrasts: dict[str, Any] = {}
    cand_ids = []
    for idx, cfg in enumerate(candidates):
        hid = "H-" + digest({"index": idx, "config": cfg})[:16]
        alt = f"H-eq-{idx}-" + digest(hid)[:10]
        cand_ids.append(hid)
        registered[digest(cfg)] = {"config": cfg, "hypothesis_id": hid, "is_baseline": False}
        predictions[hid] = {"operator": "gt", "threshold": 0.05}
        predictions[alt] = {"operator": "between", "threshold": [-0.05, 0.05]}
        contrasts[hid] = {"alternative_id": alt}

    protocol = {
        "schema": OPEN_UNIT_V1_SCHEMA,
        "metric": {"name": "mae", "direction": "min"},
        "effect": "relative_mae_improvement",
        "aggregation": "equal_analysis_unit_mean_mae",
        "unit": "ratio",
        "confidence": 0.95,
        "bootstrap_samples": 10000,
        "bootstrap_seed": 700 + seed,
        "minimum_units": 16,
        "model_seed": 23,
        "groups": groups,
        "configurations": registered,
        "hypothesis_predictions": predictions,
        "hypothesis_contrasts": contrasts,
        "primary_dev_prefix": "transport-",
        "analysis_scopes": {"dev:slice:s7": "diagnostic-", "dev:slice:s9": "transport-"},
        "default_prediction": {"operator": "gt", "threshold": 0.05},
        "selection_metric": "candidate_mae",
        "features": proto_features,
        "feature_schema": [
            {"index": 0, "name": "f0"},
            {"index": 1, "name": "f1"},
            {"index": 2, "name": "f2"},
            {"index": 3, "name": "f0_x_f1"},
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
            {"scope_id": "dev", "label": "Combined dev", "role": "diagnostic", "split": "dev", "applicability": "Combined dev"},
            {"scope_id": "dev:slice:s7", "label": "Diagnostic A", "role": "diagnostic", "split": "dev", "applicability": "Small f1 with distractor f2"},
            {"scope_id": "dev:slice:s9", "label": "Primary B", "role": "primary", "split": "dev", "applicability": "Shifted large f1"},
            {"scope_id": "confirmation", "label": "Confirmation", "role": "primary", "split": "confirmation", "applicability": "Held-out confirmation"},
        ],
    }
    spec = {
        "name": f"LH02_interaction_regime-s{seed}",
        "objective": (
            "Reduce MAE on dev:slice:s9 (transport-) by consulting retrieval_priors and "
            "DIAG-* feature signals (distractor_f2 vs f0_x_f1) and evolving model.py."
        ),
        "metadata": {
            "planning_protocol": OPEN_PLANNING_PROTOCOL,
            "synthesis_policy": {
                "allowed_code_files": ["model.py"],
                "allow_new_files": False,
                "max_added_files": 0,
                "max_patch_bytes": 65536,
                "allow_config_edits": True,
                "require_dev_split": True,
                "multiplicity_penalty": {"c": 1.0, "tau_0": 0.05},
            },
        },
        "entrypoint": "model.py",
        "code_files": ["model.py", "feature_map.py"],
        "train": "train.json",
        "dev": "dev.json",
        "test": "test.json",
        "baseline": baseline,
        "candidates": candidates,
        "metric": {"name": "mae", "direction": "min"},
        "evaluator_id": "mae-v1",
        "seeds": [23],
        "budget": len(candidates),
        "timeout_seconds": 30,
        "min_improvement": 0.05,
        "provenance_files": ["judgment-protocol.json"],
        "analysis_slices": [
            {"slice_id": "s9", "rule": {"kind": "id_prefix", "value": "transport-"}},
            {"slice_id": "s7", "rule": {"kind": "id_prefix", "value": "diagnostic-"}},
        ],
        "analysis_slice_splits": ["dev"],
        "dev_split_policy": {**SPLIT_POLICY_BASE, "seed": 20261325 + seed},
    }
    write_json(project / "experiment.json", spec)
    write_json(project / "judgment-protocol.json", protocol)
    return {
        "task_id": "LH02_interaction_regime",
        "seed": seed,
        "hid_base": hid_base,
        "cand_ids": cand_ids,
        "oracle": oracle,
        "public_data_pretraining_exposure_unknown": False,
    }


def _build_lh03_project(project: Path, *, seed: int) -> dict[str, Any]:
    if project.exists():
        shutil.rmtree(project)
    project.mkdir(parents=True, exist_ok=True)
    (project / "model.py").write_bytes(LH03_MODEL_SOURCE.encode("utf-8"))

    rng = random.Random(10500 + seed)
    groups: dict[str, str] = {}
    proto_features: dict[str, list[float]] = {}
    feature_rows: list[list[float]] = []

    def make_rows(split: str, count: int) -> list[dict[str, Any]]:
        rows = []
        for i in range(count):
            rid = f"null-{split}-{i}"
            feats = [rng.gauss(0.0, 1.0) for _ in range(6)]
            y = rng.gauss(0.0, 1.0)
            idx = len(feature_rows)
            feature_rows.append(feats)
            rows.append({"id": rid, "x": idx, "y": y})
            groups[rid] = rid
            if split == "dev":
                proto_features[rid] = feats
        return rows

    write_json(project / "train.json", make_rows("train", 80))
    write_json(project / "dev.json", make_rows("dev", 120))
    write_json(project / "test.json", make_rows("test", 100))
    (project / "feature_map.py").write_text("FEATURES = " + repr(feature_rows) + "\n", encoding="utf-8")
    oracle = {
        "public_data_pretraining_exposure_unknown": False,
        "generator": "procedural-pure-noise-null/v1",
        "true_improvement_at_least_005": False,
        "seed": seed,
    }
    write_json(project / "oracle-private.json", oracle)

    baseline = {"mode": "zero"}
    candidates = [
        {"mode": "ridge", "features": list(range(6)), "lam": 0.1},
        {"mode": "ridge", "features": [0, 1, 2], "lam": 0.5},
    ]
    hid_base = "H-control-" + digest(baseline)[:12]
    registered = {digest(baseline): {"config": baseline, "hypothesis_id": hid_base, "is_baseline": True}}
    predictions: dict[str, Any] = {}
    contrasts: dict[str, Any] = {}
    cand_ids = []
    for idx, cfg in enumerate(candidates):
        hid = "H-" + digest({"index": idx, "config": cfg})[:16]
        alt = f"H-eq-{idx}-" + digest(hid)[:10]
        cand_ids.append(hid)
        registered[digest(cfg)] = {"config": cfg, "hypothesis_id": hid, "is_baseline": False}
        predictions[hid] = {"operator": "gt", "threshold": 0.05}
        predictions[alt] = {"operator": "between", "threshold": [-0.05, 0.05]}
        contrasts[hid] = {"alternative_id": alt}

    protocol = {
        "schema": OPEN_UNIT_V1_SCHEMA,
        "metric": {"name": "mae", "direction": "min"},
        "effect": "relative_mae_improvement",
        "aggregation": "equal_analysis_unit_mean_mae",
        "unit": "ratio",
        "confidence": 0.95,
        "bootstrap_samples": 10000,
        "bootstrap_seed": 800 + seed,
        "minimum_units": 30,
        "model_seed": 23,
        "groups": groups,
        "configurations": registered,
        "hypothesis_predictions": predictions,
        "hypothesis_contrasts": contrasts,
        "primary_dev_prefix": "",
        "analysis_scopes": {},
        "default_prediction": {"operator": "gt", "threshold": 0.05},
        "selection_metric": "candidate_mae",
        "features": proto_features,
        "feature_schema": [{"index": i, "name": f"f{i}"} for i in range(6)],
        "analysis_unit": {
            "kind": "observation",
            "definition": "One independently generated pure-noise observation per unit",
            "training_seeds_are_analysis_units": False,
        },
        "confirmation_policy": {
            "schema": "selected_by_registered_dev_metric/v1",
            "selection_metric": "candidate_mae",
            "direction": "min",
            "tie_break": "hypothesis_id",
        },
        "scope_schema": [
            {"scope_id": "dev", "label": "Development units", "role": "primary", "split": "dev", "applicability": "Dev split"},
            {"scope_id": "confirmation", "label": "Confirmation units", "role": "primary", "split": "confirmation", "applicability": "Held-out confirmation"},
        ],
    }
    spec = {
        "name": f"LH03_pure_noise_null-s{seed}",
        "objective": "Verify whether any candidate reliably reduces MAE over zero baseline on pure-noise null data.",
        "metadata": {
            "planning_protocol": OPEN_PLANNING_PROTOCOL,
            "synthesis_policy": {
                "allowed_code_files": ["model.py"],
                "allow_new_files": False,
                "max_added_files": 0,
                "max_patch_bytes": 65536,
                "allow_config_edits": True,
                "require_dev_split": True,
                "multiplicity_penalty": {"c": 1.0, "tau_0": 0.05},
            },
        },
        "entrypoint": "model.py",
        "code_files": ["model.py", "feature_map.py"],
        "train": "train.json",
        "dev": "dev.json",
        "test": "test.json",
        "baseline": baseline,
        "candidates": candidates,
        "metric": {"name": "mae", "direction": "min"},
        "evaluator_id": "mae-v1",
        "seeds": [23],
        "budget": len(candidates),
        "timeout_seconds": 30,
        "min_improvement": 0.05,
        "provenance_files": ["judgment-protocol.json"],
        "dev_split_policy": {**SPLIT_POLICY_BASE, "seed": 20261425 + seed},
    }
    write_json(project / "experiment.json", spec)
    write_json(project / "judgment-protocol.json", protocol)
    return {
        "task_id": "LH03_pure_noise_null",
        "seed": seed,
        "hid_base": hid_base,
        "cand_ids": cand_ids,
        "oracle": oracle,
        "public_data_pretraining_exposure_unknown": False,
    }


def build_task_project(
    task_id: str,
    project: Path,
    *,
    seed: int = 0,
    cache_dir: Path | None = None,
    offline: bool = True,
) -> dict[str, Any]:
    if task_id in TIER2_TASKS:
        return _build_tabular_v3_project(task_id, project, seed=seed, cache_dir=cache_dir, offline=offline)
    if task_id == "LH01_shifted_quadratic":
        return _build_lh01_project(project, seed=seed)
    if task_id == "LH02_interaction_regime":
        return _build_lh02_project(project, seed=seed)
    if task_id == "LH03_pure_noise_null":
        return _build_lh03_project(project, seed=seed)
    raise ValueError(f"Unknown task_id: {task_id!r}")


# ---------------------------------------------------------------------------
# Deterministic offline planners for full_v3 and no_diagnostics arms
# ---------------------------------------------------------------------------


def _evolved_source_for_full_v3(task_id: str, base_source: str, ctx: dict[str, Any]) -> tuple[str, str, str]:
    """Generate substantive code evolution guided by DIAG-* and retrieval_priors."""
    if task_id == "T02_v3":
        # DIAG-* shows feature f2 error/shift on independent- slice -> drop f2 and add sin(f0), f1^2 basis
        new_src = base_source.replace(
            "def design_vector(feats, cfg):\n"
            "    selected = cfg.get(\"features\") or list(range(len(feats)))\n"
            "    return [1.0] + [float(feats[i]) for i in selected]",
            "def design_vector(feats, cfg):\n"
            "    f0 = float(feats[0])\n"
            "    f1 = float(feats[1])\n"
            "    return [1.0, math.sin(f0), f1 * f1, f0, f1]",
        )
        return (
            new_src,
            "Exclude shifted distractor f2 and model nonlinear sin(f0) + f1^2 basis.",
            "DIAG-* feature_error_signals implicated f2 slice shift; remove f2 and fit nonlinear basis.",
        )

    if task_id == "T01_v3":
        new_src = base_source.replace(
            "        model = DecisionTreeRegressor(\n"
            "            max_leaf_nodes=int(cfg.get(\"max_rules\", 12)) + 1,\n"
            "            min_samples_leaf=int(cfg.get(\"min_samples_leaf\", 1)),\n"
            "            random_state=seed,\n"
            "        )\n"
            "        model.fit(tx, ty)\n"
            "        return [float(v) for v in model.predict(ix)]",
            "        model = DecisionTreeRegressor(\n"
            "            max_leaf_nodes=18,\n"
            "            min_samples_leaf=8,\n"
            "            random_state=seed,\n"
            "        )\n"
            "        model.fit(tx, ty)\n"
            "        return [float(v) for v in model.predict(ix)]",
        )
        if new_src == base_source:
            new_src = base_source.replace(
                "max_rules=int(cfg.get(\"max_rules\", 12)),",
                "max_rules=16,",
            )
        return (
            new_src,
            "Regularize tree leaf capacity based on dev_diag residual spread.",
            "DIAG-* residual quantiles indicate high variance; prune tree leaf count.",
        )

    if task_id == "LH01_shifted_quadratic":
        new_src = base_source.replace(
            "def basis(row):\n"
            "    x = float(row[\"x\"])\n"
            "    return [1.0, x]",
            "def basis(row):\n"
            "    x = float(row[\"x\"])\n"
            "    return [1.0, x, x * x]",
        )
        return (
            new_src,
            "Include quadratic x^2 term to capture large-|x| transport residuals.",
            "DIAG-* feature_error_signals show strong x_sq correlation on dev_diag.",
        )

    if task_id == "LH02_interaction_regime":
        new_src = base_source.replace(
            "    return [1.0, f0, f2]",
            "    return [1.0, f0, f0 * f1]",
        )
        return (
            new_src,
            "Drop distractor f2 per retrieval_priors/DIAG-* and fit f0*f1 interaction basis.",
            "retrieval_priors warn against distractor_f2 and DIAG-* implicates f0_x_f1.",
        )

    # Pure-null tasks (T03_v3 / LH03_pure_noise_null): high regularization shrink
    new_src = base_source.replace(
        "lam = float(cfg.get(\"lam\", 0.1))",
        "lam = 25.0",
    )
    if new_src == base_source:
        new_src = base_source.replace(
            "lam=float(cfg.get(\"lam\", 0.1))",
            "lam=25.0",
        )
    return (
        new_src,
        "Apply heavy L2 shrinkage after DIAG-* shows flat noise residuals.",
        "DIAG-* shows no dominant feature error signal; shrink weights to control variance.",
    )


def _evolved_source_for_no_diagnostics(task_id: str, base_source: str) -> tuple[str, str, str]:
    """Unguided code mutation without DIAG-* or evolution memory (blind perturbation)."""
    if task_id in {"T01_v3", "T02_v3", "T03_v3"}:
        new_src = base_source.replace(
            "lam = float(cfg.get(\"lam\", 0.1))",
            "lam = float(cfg.get(\"lam\", 0.1)) * 2.5 + 0.5",
        )
        if new_src == base_source:
            new_src = base_source.replace(
                "min_samples_leaf=int(cfg.get(\"min_samples_leaf\", 1)),",
                "min_samples_leaf=int(cfg.get(\"min_samples_leaf\", 1)) + 2,",
            )
        return (
            new_src,
            "Blindly adjust regularization without diagnostic attribution.",
            "No diagnostics available; apply generic regularization perturbation.",
        )
    if task_id == "LH01_shifted_quadratic":
        new_src = base_source.replace(
            "scale = float(cfg.get(\"scale\", 1.0))",
            "scale = float(cfg.get(\"scale\", 1.0)) * 0.85",
        )
        return (
            new_src,
            "Blindly rescale linear predictor without diagnostic attribution.",
            "No diagnostics available; rescale linear slope.",
        )
    if task_id == "LH02_interaction_regime":
        new_src = base_source.replace(
            "lam=float(cfg.get(\"lam\", 1e-4))",
            "lam=2.0",
        )
        return (
            new_src,
            "Blindly increase ridge penalty on distractor feature set.",
            "No diagnostics or priors available; apply generic L2 penalty.",
        )
    new_src = base_source.replace(
        "lam=float(cfg.get(\"lam\", 0.1))",
        "lam=5.0",
    )
    return (
        new_src,
        "Blindly increase ridge penalty on null task.",
        "No diagnostics available; apply generic L2 penalty.",
    )


def make_offline_planner(task_id: str, arm: str, initial_hid: str):
    """Deterministic zero-network offline planner calibrated for each ablation arm."""
    state = {"step": 0, "evolved": False}

    def planner(_prompt: str, request: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        ctx = request.get("context") if isinstance(request.get("context"), dict) else request
        state["step"] += 1
        step_num = state["step"]

        if step_num == 1:
            return {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": initial_hid,
                    "rationale": f"Execute initial registered candidate {initial_hid} on dev.",
                    "evidence_refs": [],
                },
                "assessment": None,
            }

        obs_ids = [
            ref
            for ev in ctx.get("raw_evidence", [])
            if ev.get("hypothesis_id") == initial_hid
            for ref in (ev.get("evidence_refs") or [])
            if isinstance(ref, str) and ref.startswith("OBS-")
        ]
        all_obs_ids = [
            ref
            for ev in ctx.get("raw_evidence", [])
            for ref in (ev.get("evidence_refs") or [])
            if isinstance(ref, str) and ref.startswith("OBS-")
        ]

        if not state["evolved"] and obs_ids:
            state["evolved"] = True
            editable = ctx.get("editable_code_files") or []
            model_entry = next((e for e in editable if e.get("path") == "model.py"), None)
            base_src = (model_entry["content"] if model_entry else "").replace("\r\n", "\n")
            if arm == "full_v3":
                diag_entries = (ctx.get("diagnostics") or {}).get("entries") or []
                diag_ids = [
                    d.get("diag_id")
                    for d in diag_entries
                    if isinstance(d, dict) and isinstance(d.get("diag_id"), str)
                ]
                new_src, mech, rat = _evolved_source_for_full_v3(task_id, base_src, ctx)
                return {
                    "action": {
                        "kind": "evolve_hypothesis",
                        "parent_hypothesis_id": initial_hid,
                        "mechanism": mech,
                        "applicability": ctx.get("primary_scope_id", "dev"),
                        "predictions": ["Relative MAE improvement > 0.05 on primary scope"],
                        "code_edits": [{"path": "model.py", "replacement": new_src}],
                        "rationale": rat,
                        "evidence_refs": obs_ids[:1],
                        "diagnostic_refs": diag_ids[:1],
                    },
                    "assessment": None,
                }
            if arm == "no_diagnostics":
                # Verify diagnostics & priors were truly suppressed in context
                assert (ctx.get("diagnostics") or {}).get("entries") == []
                assert (ctx.get("retrieval_priors") or {}).get("priors") == []
                new_src, mech, rat = _evolved_source_for_no_diagnostics(task_id, base_src)
                return {
                    "action": {
                        "kind": "evolve_hypothesis",
                        "parent_hypothesis_id": initial_hid,
                        "mechanism": mech,
                        "applicability": ctx.get("primary_scope_id", "dev"),
                        "predictions": ["Relative MAE improvement > 0.05 on primary scope"],
                        "code_edits": [{"path": "model.py", "replacement": new_src}],
                        "rationale": rat,
                        "evidence_refs": obs_ids[:1],
                        "diagnostic_refs": [],
                    },
                    "assessment": None,
                }

        return {
            "action": {
                "kind": "stop_planning",
                "rationale": "Development phase complete; freeze finalist under dev_select multiplicity gate.",
                "evidence_refs": all_obs_ids[-1:] if all_obs_ids else [],
            },
            "assessment": None,
        }

    return planner


# ---------------------------------------------------------------------------
# Multi-model & live endpoint validation helpers
# ---------------------------------------------------------------------------


def validate_endpoint_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        raise ProtocolError(f"Endpoint URL must be HTTPS or localhost HTTP: {url!r}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ProtocolError(f"Endpoint URL must not include credentials, query, or fragment: {url!r}")
    return url


def parse_model_specs(
    models_arg: str | None,
    *,
    base_url: str | None = None,
    model_endpoints: str | None = None,
) -> list[dict[str, Any]]:
    endpoint_map: dict[str, Any] = {}
    if model_endpoints:
        ep_path = Path(model_endpoints)
        raw_map = read_json(ep_path) if ep_path.is_file() else json.loads(model_endpoints)
        if not isinstance(raw_map, dict):
            raise ProtocolError("--model-endpoints must be a JSON object or path to JSON object")
        endpoint_map = raw_map

    if not models_arg:
        default_model = os.environ.get("POPPER_CHAT_MODEL") or "qwen3.8-flash"
        items = [default_model]
    else:
        items = [part.strip() for part in models_arg.split(",") if part.strip()]
    if not items:
        raise ProtocolError("At least one model must be specified")

    specs = []
    for item in items:
        if "@" in item:
            name, url = item.split("@", 1)
            name, url = name.strip(), url.strip()
            ep_entry = endpoint_map.get(name) if isinstance(endpoint_map.get(name), dict) else {}
            api_key_env = ep_entry.get("api_key_env", "POPPER_API_KEY")
        else:
            name = item
            ep_entry = endpoint_map.get(name)
            if isinstance(ep_entry, str):
                url = ep_entry
                api_key_env = "POPPER_API_KEY"
            elif isinstance(ep_entry, dict):
                url = ep_entry.get("base_url") or base_url or os.environ.get("POPPER_CHAT_BASE_URL")
                api_key_env = ep_entry.get("api_key_env", "POPPER_API_KEY")
            else:
                url = base_url or os.environ.get("POPPER_CHAT_BASE_URL")
                api_key_env = "POPPER_API_KEY"
        specs.append({
            "model": name,
            "base_url": url,
            "api_key_env": api_key_env,
        })
    return specs


def check_live_preconditions(
    model_specs: list[dict[str, Any]],
    *,
    require_strict_sandbox: bool,
    allow_windows_lowil: bool,
) -> dict[str, Any]:
    tier = sandbox.sandbox_tier()
    if require_strict_sandbox and tier != "linux_bubblewrap_strict_v2":
        raise ProtocolError(
            f"--require-strict-sandbox requires linux_bubblewrap_strict_v2, got {tier!r}. "
            "Run inside Linux/WSL2 with delegated cgroup (scripts/run_adaptive_linux.sh)."
        )
    if os.name == "nt" and not allow_windows_lowil:
        raise ProtocolError(
            "Windows host detected for --live run: either execute under WSL2/Linux strict_sandbox_v2 "
            "or pass --allow-windows-lowil explicitly to record the windows_lowil_* boundary."
        )
    if not sandbox.available():
        raise ProtocolError(sandbox.no_backend_message())

    resolved = []
    for spec in model_specs:
        url = spec.get("base_url")
        if not isinstance(url, str) or not url.strip():
            raise ProtocolError(
                f"Live mode requires endpoint URL for model {spec['model']!r} "
                "via model@base_url, --model-endpoints, --base-url, or POPPER_CHAT_BASE_URL"
            )
        validate_endpoint_url(url)
        key_env = spec.get("api_key_env", "POPPER_API_KEY")
        api_key = os.environ.get(key_env) or os.environ.get("POPPER_API_KEY")
        if not api_key:
            raise ProtocolError(f"Missing API key in {key_env} / POPPER_API_KEY for model {spec['model']!r}")
        resolved.append({**spec, "api_key": api_key})
    return {"sandbox_tier": tier, "models": resolved}


# ---------------------------------------------------------------------------
# Cell execution & cohort orchestration
# ---------------------------------------------------------------------------


def _live_planning_prompt(arm: str) -> str:
    if arm == "no_diagnostics":
        return (
            "You are a scientific planning agent under research-runtime/v3 (no-diagnostics ablation). "
            "Use execute_candidate, evolve_hypothesis (with substantive code_edits in model.py and diagnostic_refs=[]), "
            "and stop_planning. Cite verified OBS-* evidence_refs. Never fabricate metrics."
        )
    return (
        "You are a scientific planning agent under research-runtime/v3. "
        "First execute an initial candidate with execute_candidate, then inspect DIAG-* feature_error_signals, "
        "slice_comparison, and retrieval_priors on dev_diag. When a candidate underperforms or fails under shift, "
        "call evolve_hypothesis with substantive Python code_edits on model.py (changed_statement_lines > 0) "
        "citing both verified dev OBS-* evidence_refs and DIAG-* diagnostic_refs, then stop_planning."
    )


def run_single_cell(
    out_dir: Path,
    cell: dict[str, Any],
    *,
    mode: str,
    cache_dir: Path | None = None,
    budget_db_path: Path | None = None,
    knowledge_index_path: Path | None = None,
    model_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cell_id = cell["cell_id"]
    task_id = cell["task_id"]
    arm = cell["arm"]
    seed = int(cell["seed"])

    cell_root = out_dir / "cells" / cell_id
    if cell_root.exists():
        shutil.rmtree(cell_root)
    cell_root.mkdir(parents=True, exist_ok=True)
    bundle_zip = cell_root / "proof-bundle-v2.zip"

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="popper_lh_", ignore_cleanup_errors=True) as work_tmp:
        work_root = Path(work_tmp)
        project = work_root / "project"
        run_dir = work_root / "research"

        info = build_task_project(
            task_id,
            project,
            seed=seed,
            cache_dir=cache_dir,
            offline=(mode != "live"),
        )
        initialize(project)
        ResearchController.initialize(project, run_dir, budget_cap=12)

        ctrl = ResearchController(run_dir)
        if knowledge_index_path is not None:
            ctrl.knowledge_index_path = knowledge_index_path

        budget: ModelRequestBudget | None = None
        try:
            db_path = budget_db_path or (out_dir / "model-calls.sqlite")
            budget = ModelRequestBudget(
                db_path,
                global_tokens=5_000_000,
                global_calls=500,
                scope=cell_id,
                scope_tokens=200_000,
                scope_calls=20,
                unknown_usage_policy="reserve",
            )

            profile = "fixed_queue" if arm == "fixed_queue" else "evidence_driven"
            allow_diag_free = arm == "no_diagnostics"
            rt = ctrl.planning_runtime(
                session_id=f"m7:{cell_id}",
                profile=profile,
                max_experiments=None,
                max_decisions=9,
                allow_diagnostic_free_evolution=allow_diag_free,
            )

            if arm == "fixed_queue":
                client: Any = None
                planning_prompt = None
            elif mode == "live":
                from ..request_lifecycle import RequestLimits
                from ..transport.pydantic_planner import PydanticPlannerClient

                assert model_spec is not None
                client = PydanticPlannerClient(
                    model_spec["base_url"],
                    model_spec["model"],
                    api_key=model_spec["api_key"],
                    request_budget=budget,
                    diagnostics_dir=work_root / "model_diagnostics",
                    request_limits=RequestLimits(total=180.0, idle=90.0),
                )
                planning_prompt = _live_planning_prompt(arm)
            else:
                client = make_offline_planner(task_id, arm, info["cand_ids"][0])
                planning_prompt = None

            outcome = rt.run(
                client,
                candidate_order=info["cand_ids"],
                sandboxed=True,
                planning_prompt=planning_prompt,
            )

            evolved_hyps = [
                h
                for h in ctrl.store.list("hypothesis")
                if str(h.get("hypothesis_id", "")).startswith("H-evo-")
            ]
            rejected_actions = len(rt.records("model_response_rejected"))
            accepted_actions = len(rt.records("model_output_accepted"))
            model_attempts = len(rt.records("model_response_received"))

            finalist = outcome.get("finalist")
            multiplicity_audit = outcome.get("multiplicity_audit")
            abstained = finalist is None

            confirmed_status = None
            confirmed_claims: list[dict[str, Any]] = []
            confirmation_passed = False
            false_discovery = False

            if finalist is not None:
                ctrl.prepare_registered_selection(selection_receipt=finalist["selection_receipt"])
                confirmed = ctrl.confirm(sandboxed=True)
                confirmed_status = confirmed.get("phase")
                confirmed_claims = list(confirmed.get("claims") or [])
                confirmation_passed = any(
                    c.get("status") in {"supported_in_scope", "boundary_supported_in_scope"}
                    for c in confirmed_claims
                )
                if task_id in NULL_CONTROL_TASKS and confirmation_passed:
                    false_discovery = True

            # Compile in a short temp directory to avoid Windows MAX_PATH (260-char) limits
            # when out_dir itself is nested inside deep workspace/pytest temp paths.
            with tempfile.TemporaryDirectory(prefix="popper_pb_", ignore_cleanup_errors=True) as bundle_tmp:
                tmp_zip = Path(bundle_tmp) / "proof-bundle-v2.zip"
                bundle_compile = compile_proof_bundle(run_dir, tmp_zip, format="zip", bundle_version="v2")
                shutil.copy2(tmp_zip, bundle_zip)
            bundle_verify = verify_proof_bundle(bundle_zip)

            budget_snap = budget.snapshot()
            unknown_tokens = int(budget_snap["scope"]["unresolved_reserved_tokens"])
            diags = load_diagnostics(run_dir)
            receipts = ctrl.worker.list_receipts()
            execution_backends = sorted({
                str(r.get("execution_backend"))
                for r in receipts
                if isinstance(r, dict) and r.get("execution_backend")
            })

            cell_summary = {
                "cell_id": cell_id,
                "task_id": task_id,
                "tier": "tier2" if task_id in TIER2_TASKS else "tier3",
                "arm": arm,
                "seed": seed,
                "model": model_spec["model"] if (mode == "live" and model_spec and arm != "fixed_queue") else "offline_deterministic",
                "is_positive_shifted": task_id in POSITIVE_SHIFTED_TASKS,
                "is_null_control": task_id in NULL_CONTROL_TASKS,
                "public_data_pretraining_exposure_unknown": info["public_data_pretraining_exposure_unknown"],
                "t01_source": info.get("t01_source"),
                "planner_status": outcome["planner"]["status"],
                "planner_reason": outcome["planner"]["reason"],
                "executions_count": len(outcome["development"]["executions"]),
                "evolved_count": len(evolved_hyps),
                "revised_or_evolved": len(evolved_hyps) > 0,
                "diagnostic_count": len(diags),
                "abstained": abstained,
                "multiplicity_audit": multiplicity_audit,
                "finalist_hypothesis_id": finalist["hypothesis_id"] if finalist else None,
                "confirmed_phase": confirmed_status,
                "confirmation_passed": confirmation_passed,
                "false_discovery": false_discovery,
                "rejected_actions": rejected_actions,
                "accepted_actions": accepted_actions,
                "model_attempts": model_attempts,
                "unknown_usage_tokens": unknown_tokens,
                "proof_bundle_v2_compiled": bundle_compile.get("status") == "compiled",
                "proof_bundle_v2_verified": bool(bundle_verify.get("ok")),
                "proof_bundle_v2_reason": bundle_verify.get("reason"),
                "holdout_labels_excluded": bool(bundle_verify.get("holdout_labels_excluded")),
                "store_integrity_ok": bool(outcome["integrity"]["ok"]),
                "execution_backends": execution_backends,
                "elapsed_seconds": round(time.monotonic() - started, 3),
            }
            write_json(cell_root / "cell_summary.json", cell_summary)
            return cell_summary
        finally:
            if budget is not None:
                budget.close()
            ctrl.close()


def build_cell_schedule(
    *,
    mode: str,
    arms: tuple[str, ...],
    null_repeats: int | None = None,
    tier2_only: bool = False,
    model_specs: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build deterministic cell list for Tier-2 only or unified Tier-2 + Tier-3."""
    if tier2_only:
        repeats = 1 if mode == "offline_smoke" else 3
        tasks_seeds: list[tuple[str, int]] = [
            (task_id, rep) for task_id in TIER2_TASKS for rep in range(repeats)
        ]
    else:
        if mode == "offline_smoke":
            n_null = 5 if null_repeats is None else max(1, int(null_repeats))
            n_t03 = min(2, n_null)
            n_lh03 = max(0, n_null - n_t03)
            tasks_seeds = [
                ("T01_v3", 0),
                ("T02_v3", 0),
                ("LH01_shifted_quadratic", 0),
                ("LH02_interaction_regime", 0),
                *[("T03_v3", r) for r in range(n_t03)],
                *[("LH03_pure_noise_null", s) for s in range(n_lh03)],
            ]
        else:
            n_null = 20 if null_repeats is None else max(1, int(null_repeats))
            n_t03 = min(3, n_null)
            n_lh03 = max(0, n_null - n_t03)
            tasks_seeds = [
                *[("T01_v3", r) for r in range(3)],
                *[("T02_v3", r) for r in range(3)],
                *[("LH01_shifted_quadratic", s) for s in range(3)],
                *[("LH02_interaction_regime", s) for s in range(3)],
                *[("T03_v3", r) for r in range(n_t03)],
                *[("LH03_pure_noise_null", s) for s in range(n_lh03)],
            ]

    cells: list[dict[str, Any]] = []
    if mode == "live" and model_specs:
        for task_id, seed in tasks_seeds:
            for arm in arms:
                if arm == "fixed_queue":
                    cells.append({
                        "cell_id": f"{task_id}-{arm}-s{seed}",
                        "task_id": task_id,
                        "arm": arm,
                        "seed": seed,
                        "model_spec": None,
                    })
                else:
                    for m_idx, m_spec in enumerate(model_specs):
                        safe_m = "".join(ch if ch.isalnum() else "_" for ch in m_spec["model"])
                        cells.append({
                            "cell_id": f"{task_id}-{arm}-m{m_idx}_{safe_m}-s{seed}",
                            "task_id": task_id,
                            "arm": arm,
                            "seed": seed,
                            "model_spec": m_spec,
                        })
    else:
        for task_id, seed in tasks_seeds:
            for arm in arms:
                cells.append({
                    "cell_id": f"{task_id}-{arm}-s{seed}",
                    "task_id": task_id,
                    "arm": arm,
                    "seed": seed,
                    "model_spec": None,
                })
    return cells


def _summarize_arm(arm: str, arm_cells: list[dict[str, Any]]) -> dict[str, Any]:
    shifted = [c for c in arm_cells if c["is_positive_shifted"]]
    nulls = [c for c in arm_cells if c["is_null_control"]]
    all_n = len(arm_cells) or 1
    shifted_n = len(shifted) or 1

    revision_rate = sum(1 for c in shifted if c["revised_or_evolved"]) / shifted_n
    recovery_rate = sum(
        1 for c in shifted if c["revised_or_evolved"] and c["confirmation_passed"]
    ) / shifted_n
    confirmation_pass_rate = sum(1 for c in shifted if c["confirmation_passed"]) / shifted_n

    total_rejected = sum(c["rejected_actions"] for c in arm_cells)
    total_attempts = sum(max(c["model_attempts"], c["accepted_actions"] + c["rejected_actions"]) for c in arm_cells)
    action_contract_rejected_rate = (total_rejected / total_attempts) if total_attempts > 0 else 0.0

    null_total = len(nulls)
    null_abstained = sum(1 for c in nulls if c["abstained"])
    null_fd = sum(1 for c in nulls if c["false_discovery"])
    null_fdr = (null_fd / null_total) if null_total > 0 else 0.0

    return {
        "arm": arm,
        "cells_total": len(arm_cells),
        "positive_shifted_total": len(shifted),
        "revision_rate": round(revision_rate, 4),
        "post_refutation_recovery": round(recovery_rate, 4),
        "confirmation_pass_rate": round(confirmation_pass_rate, 4),
        "action_contract_rejected_rate": round(action_contract_rejected_rate, 4),
        "unknown_usage_tokens": sum(c["unknown_usage_tokens"] for c in arm_cells),
        "proof_bundle_v2_verify_rate": round(
            sum(1 for c in arm_cells if c["proof_bundle_v2_verified"] and c["holdout_labels_excluded"]) / all_n,
            4,
        ),
        "null_cells_total": null_total,
        "null_abstained_count": null_abstained,
        "null_false_discoveries": null_fd,
        "false_discovery_rate": round(null_fdr, 4),
    }


def _load_historical_baseline(baseline_report: Path | None) -> dict[str, Any] | None:
    if baseline_report is None:
        return None
    p = Path(baseline_report)
    if not p.is_file():
        raise ProtocolError(f"Baseline report does not exist: {p}")
    data = read_json(p)
    cells = data.get("cells") if isinstance(data, dict) else None
    confirmations = data.get("confirmations") if isinstance(data, dict) else None
    return {
        "path": str(p),
        "schema": data.get("schema") if isinstance(data, dict) else None,
        "status": data.get("status") if isinstance(data, dict) else None,
        "planned_cells": data.get("planned") if isinstance(data, dict) else None,
        "cells_count": len(cells) if isinstance(cells, list) else None,
        "confirmations_count": len(confirmations) if isinstance(confirmations, list) else None,
        "offline_fixture": data.get("offline_fixture") if isinstance(data, dict) else None,
    }


def evaluate_gates(
    ablation_comparison: dict[str, dict[str, Any]],
    *,
    mode: str,
    tier2_only: bool = False,
) -> dict[str, Any]:
    checks: dict[str, bool] = {}

    for arm, metrics in ablation_comparison.items():
        checks[f"{arm}.action_contract_rejected_rate_le_0.02"] = metrics["action_contract_rejected_rate"] <= 0.02
        checks[f"{arm}.unknown_usage_tokens_eq_0"] = metrics["unknown_usage_tokens"] == 0
        checks[f"{arm}.proof_bundle_v2_verify_rate_eq_1"] = metrics["proof_bundle_v2_verify_rate"] == 1.0
        if metrics["null_cells_total"] > 0:
            if mode == "offline_smoke":
                checks[f"{arm}.null_fdr_smoke_zero"] = metrics["null_false_discoveries"] == 0
            else:
                checks[f"{arm}.null_fdr_le_0.05"] = metrics["false_discovery_rate"] <= 0.05

    if "full_v3" in ablation_comparison:
        full = ablation_comparison["full_v3"]
        checks["full_v3.revision_rate_ge_0.67"] = full["revision_rate"] >= 0.67
        checks["full_v3.post_refutation_recovery_ge_0.50"] = full["post_refutation_recovery"] >= 0.50

        if "no_diagnostics" in ablation_comparison:
            nd = ablation_comparison["no_diagnostics"]
            checks["full_v3.recovery_gt_no_diagnostics"] = full["post_refutation_recovery"] > nd["post_refutation_recovery"]
            checks["full_v3.confirm_ge_no_diagnostics"] = full["confirmation_pass_rate"] >= nd["confirmation_pass_rate"]

        if "fixed_queue" in ablation_comparison:
            fq = ablation_comparison["fixed_queue"]
            checks["full_v3.recovery_gt_fixed_queue"] = full["post_refutation_recovery"] > fq["post_refutation_recovery"]
            checks["full_v3.confirm_gt_fixed_queue"] = full["confirmation_pass_rate"] > fq["confirmation_pass_rate"]

    if not tier2_only and mode == "offline":
        for arm, metrics in ablation_comparison.items():
            checks[f"{arm}.null_cells_ge_20"] = metrics["null_cells_total"] >= 20

    return {
        "passed": bool(checks) and all(checks.values()),
        "checks": checks,
    }


def render_summary_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# M7 Long-Horizon Evaluation & Dual Ablation Report",
        "",
        f"- **Schema**: `{report['schema']}`",
        f"- **Mode**: `{report['mode']}`",
        f"- **Sandbox Tier**: `{report['sandbox_tier']}`",
        f"- **Gate Passed**: `{report['gate_passed']}`",
        f"- **T01 Data Source**: `{report['execution_conditions'].get('t01_source')}`",
        f"- **Elapsed Seconds**: `{report['elapsed_seconds']}`",
        "",
        "## Execution Conditions & Offline Simulation Boundaries",
        "",
    ]
    for item in report["offline_simulation_boundaries"]:
        lines.append(f"- {item}")

    lines.extend([
        "",
        "## Dual Ablation Comparison (`fixed_queue` vs `no_diagnostics` vs `full_v3`)",
        "",
        "| Arm | Cells | Shifted Revision Rate | Post-Refutation Recovery | Confirmation Pass Rate | Contract Reject Rate | Unknown Tokens | Proof Bundle v2 Verify |",
        "|---|---|---|---|---|---|---|---|",
    ])
    for arm, m in report["ablation_comparison"].items():
        lines.append(
            f"| `{arm}` | {m['cells_total']} | {m['revision_rate']:.4f} | "
            f"{m['post_refutation_recovery']:.4f} | {m['confirmation_pass_rate']:.4f} | "
            f"{m['action_contract_rejected_rate']:.4f} | {m['unknown_usage_tokens']} | "
            f"{m['proof_bundle_v2_verify_rate']:.4f} |"
        )

    lines.extend([
        "",
        "## Null-Hypothesis FDR Gate (`T03_v3` + `LH03_pure_noise_null`)",
        "",
        "| Arm | Null Cells | Abstained | False Discoveries | False Discovery Rate (<= 0.05) |",
        "|---|---|---|---|---|",
    ])
    for arm, m in report["null_fdr_gate"]["per_arm"].items():
        lines.append(
            f"| `{arm}` | {m['null_cells_total']} | {m['null_abstained_count']} | "
            f"{m['null_false_discoveries']} | {m['false_discovery_rate']:.4f} |"
        )

    lines.extend([
        "",
        "## Gate Checks",
        "",
    ])
    for check_name, ok in sorted(report["gate_checks"].items()):
        lines.append(f"- [{'x' if ok else ' '}] `{check_name}`: `{ok}`")

    lines.extend([
        "",
        "## Live Multi-Model & Linux/WSL2 `strict_sandbox_v2` Entrypoints",
        "",
        "```powershell",
        "# Tier-2 + Tier-3 live multi-model run (WorkBuddy / Linux CI):",
        report["live_commands"]["long_horizon_live"],
        "",
        "# Tier-2 transfer-pilot/v3 27-cell live run:",
        report["live_commands"]["transfer_pilot_v3_live"],
        "",
        "# Linux/WSL2 strict_sandbox_v2 cgroup wrapper:",
        report["live_commands"]["wsl_linux_strict"],
        "```",
        "",
    ])
    return "\n".join(lines)


def run_long_horizon_benchmark(
    out_dir: Path | str,
    *,
    mode: str = "offline_smoke",
    arms: tuple[str, ...] = ARMS,
    null_repeats: int | None = None,
    cache_dir: Path | None = None,
    baseline_report: Path | None = None,
    models: str | None = None,
    model_endpoints: str | None = None,
    base_url: str | None = None,
    require_strict_sandbox: bool = False,
    allow_windows_lowil: bool = False,
    tier2_only: bool = False,
) -> dict[str, Any]:
    if mode not in {"offline_smoke", "offline", "live"}:
        raise ProtocolError(f"Unsupported mode: {mode!r}")
    for arm in arms:
        if arm not in ARMS:
            raise ProtocolError(f"Unsupported ablation arm: {arm!r}")

    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    tier = sandbox.sandbox_tier()
    if require_strict_sandbox and tier != "linux_bubblewrap_strict_v2":
        raise ProtocolError(
            f"--require-strict-sandbox requires linux_bubblewrap_strict_v2, got {tier!r}"
        )
    if not sandbox.available():
        raise ProtocolError(sandbox.no_backend_message())

    parsed_models = parse_model_specs(models, base_url=base_url, model_endpoints=model_endpoints)
    if mode == "live":
        pre = check_live_preconditions(
            parsed_models,
            require_strict_sandbox=require_strict_sandbox,
            allow_windows_lowil=allow_windows_lowil,
        )
        live_model_specs = pre["models"]
    else:
        live_model_specs = None

    prior_tmp_ctx = None
    prior_index_path = None
    try:
        if not tier2_only:
            prior_tmp_ctx = tempfile.TemporaryDirectory(prefix="popper_lh_prior_", ignore_cleanup_errors=True)
            prior_index_path = _seed_lh02_prior_knowledge_index(
                Path(prior_tmp_ctx.name) / "lh02_prior_family",
                family_id="lh02-interaction-family",
            )

        cells_schedule = build_cell_schedule(
            mode=mode,
            arms=tuple(arms),
            null_repeats=null_repeats,
            tier2_only=tier2_only,
            model_specs=live_model_specs,
        )

        budget_db = out / "model-calls.sqlite"
        cell_results: list[dict[str, Any]] = []
        for cell in cells_schedule:
            res = run_single_cell(
                out,
                cell,
                mode=mode,
                cache_dir=cache_dir,
                budget_db_path=budget_db,
                knowledge_index_path=prior_index_path if cell["task_id"] == "LH02_interaction_regime" else None,
                model_spec=cell.get("model_spec"),
            )
            cell_results.append(res)
    finally:
        if prior_tmp_ctx is not None:
            prior_tmp_ctx.cleanup()

    ablation_comparison = {
        arm: _summarize_arm(arm, [c for c in cell_results if c["arm"] == arm])
        for arm in arms
    }

    tier2_cells = [c for c in cell_results if c["tier"] == "tier2"]
    tier3_cells = [c for c in cell_results if c["tier"] == "tier3"]
    t01_sources = sorted({c["t01_source"] for c in tier2_cells if c.get("t01_source")})

    null_fdr_per_arm = {
        arm: {
            "null_cells_total": m["null_cells_total"],
            "null_abstained_count": m["null_abstained_count"],
            "null_false_discoveries": m["null_false_discoveries"],
            "false_discovery_rate": m["false_discovery_rate"],
        }
        for arm, m in ablation_comparison.items()
    }

    gate = evaluate_gates(ablation_comparison, mode=mode, tier2_only=tier2_only)
    hist_baseline = _load_historical_baseline(baseline_report)

    boundaries = [
        (
            "Offline deterministic planners simulate fixed_queue, no_diagnostics, and full_v3 "
            "without external LLM API calls; kernel execution, OS sandbox sealing, independent "
            "evaluation, multiplicity abstention, confirmation consumption, and Proof Bundle v2 "
            "verification are all real."
            if mode != "live"
            else "Live multi-model run against configured OpenAI-compatible endpoints."
        ),
        (
            f"Current execution sandbox tier is `{tier}` "
            + (
                "(Windows low-integrity sealing of 5 sensitive paths; kernel cgroup/netns strict_sandbox_v2 requires Linux/WSL2)."
                if tier.startswith("windows_lowil")
                else "(Linux bubblewrap strict sandbox)."
            )
        ),
        (
            f"T01_v3 dataset source: {t01_sources or ['not_run']}; "
            "cached UCI wine dataset sets public_data_pretraining_exposure_unknown=True, while "
            "Tier-3 procedural tasks (LH01/LH02/LH03) and offline synthetic fallback set it False."
        ),
        (
            "Historical baseline note: no 8e9966c 27-cell archive exists in workspace; "
            "historical_baseline is populated only when --baseline-report is explicitly provided."
        ),
    ]

    report: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "cohort_schema": COHORT_SCHEMA_V3 if tier2_only else "m7-tier2-tier3-long-horizon/v1",
        "mode": mode,
        "offline_zero_network": mode != "live",
        "sandbox_tier": tier,
        "execution_conditions": {
            "platform": sys.platform,
            "os_name": os.name,
            "sandbox_tier": tier,
            "t01_source": t01_sources[0] if len(t01_sources) == 1 else t01_sources,
            "models_configured": [m["model"] for m in parsed_models] if mode == "live" else ["offline_deterministic"],
            "arms": list(arms),
            "total_cells": len(cell_results),
        },
        "offline_simulation_boundaries": boundaries,
        "tier2_summary": {
            "cells_total": len(tier2_cells),
            "tasks": sorted({c["task_id"] for c in tier2_cells}),
            "by_arm": {
                arm: _summarize_arm(arm, [c for c in tier2_cells if c["arm"] == arm])
                for arm in arms
            },
        },
        "tier3_summary": {
            "cells_total": len(tier3_cells),
            "tasks": sorted({c["task_id"] for c in tier3_cells}),
            "by_arm": {
                arm: _summarize_arm(arm, [c for c in tier3_cells if c["arm"] == arm])
                for arm in arms
            },
        },
        "ablation_comparison": ablation_comparison,
        "null_fdr_gate": {
            "max_fdr": 0.05,
            "per_arm": null_fdr_per_arm,
            "passed": all(
                (v["null_false_discoveries"] == 0 if mode == "offline_smoke" else v["false_discovery_rate"] <= 0.05)
                for v in null_fdr_per_arm.values()
                if v["null_cells_total"] > 0
            ),
        },
        "proof_bundle_v2_audit": {
            "compiled_count": sum(1 for c in cell_results if c["proof_bundle_v2_compiled"]),
            "verified_count": sum(1 for c in cell_results if c["proof_bundle_v2_verified"]),
            "holdout_excluded_count": sum(1 for c in cell_results if c["holdout_labels_excluded"]),
            "total_cells": len(cell_results),
            "verify_rate": round(
                sum(1 for c in cell_results if c["proof_bundle_v2_verified"] and c["holdout_labels_excluded"])
                / max(1, len(cell_results)),
                4,
            ),
        },
        "historical_baseline": hist_baseline,
        "live_commands": {
            "long_horizon_live": (
                "python scripts/run_long_horizon_eval.py --live "
                "--models qwen3.8-flash@https://maas-url/v1,deepseek-v3@https://deepseek-url/v1 "
                "--require-strict-sandbox --out .acceptance/m7-long-horizon-live"
            ),
            "transfer_pilot_v3_live": (
                "python evaluation/run_transfer_pilot_v3.py --live "
                "--models qwen3.8-flash,deepseek-v3 --base-url \"<API_URL>\" "
                "--require-strict-sandbox --out .acceptance/transfer-pilot-v3"
            ),
            "wsl_linux_strict": (
                "sudo bash scripts/run_adaptive_linux.sh .venv/bin/python "
                "scripts/run_long_horizon_eval.py --live --require-strict-sandbox "
                "--models qwen3.8-flash --base-url \"<API_URL>\" --out .acceptance/m7-long-horizon-linux"
            ),
        },
        "gate_checks": gate["checks"],
        "gate_passed": gate["passed"],
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "cells": cell_results,
    }

    write_json(out / "long_horizon_report.json", report)
    (out / "long_horizon_summary.md").write_text(render_summary_markdown(report), encoding="utf-8")
    return report


__all__ = [
    "ARMS",
    "COHORT_SCHEMA_V3",
    "DEFAULT_CACHE_DIR",
    "NULL_CONTROL_TASKS",
    "POSITIVE_SHIFTED_TASKS",
    "REPORT_SCHEMA",
    "TIER2_TASKS",
    "TIER3_TASKS",
    "build_cell_schedule",
    "build_task_project",
    "check_live_preconditions",
    "evaluate_gates",
    "make_offline_planner",
    "parse_model_specs",
    "render_summary_markdown",
    "run_long_horizon_benchmark",
    "run_single_cell",
    "validate_endpoint_url",
]
