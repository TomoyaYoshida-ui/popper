"""M4-3 live (or offline-smoke) end-to-end runner for research-runtime/v3 open code evolution.

Demonstrates the full verifiable scientific discovery loop in the OS sandbox:
  1. Execute baseline registered candidate (v1) in sandbox -> produce OBS-* & leak-free DIAG-*
  2. Read DIAG-* residual/feature-error attribution (on dev_diag only)
  3. Autonomously call `evolve_hypothesis` with a real code patch (changed_statement_lines > 0)
  4. Evaluate evolved revision in isolated worktree/sandbox & select finalist on dev_select
     under multiplicity penalty tau_eff(M)
  5. Open sealed confirmation set ONCE (`confirm(sandboxed=True)`)
  6. Compile & offline-verify portable Proof Bundle (`proof-bundle.zip`)

Usage (offline deterministic verification):
    python scripts/run_live_v3_open_evolution_smoke.py --offline-smoke

Usage (live external LLM):
    .\\.venv-reliability\\Scripts\\python.exe scripts/run_live_v3_open_evolution_smoke.py \\
        --base-url "https://llm-c2wn8ui67r96360q.cn-beijing.maas.aliyuncs.com/compatible-mode/v1" \\
        --model "qwen3.8-flash"
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from popper import sandbox
from popper.core import digest, initialize, write_json
from popper.model_budget import ModelRequestBudget
from popper.research.controller import ResearchController
from popper.research.diagnostics import load_diagnostics
from popper.research.open_comparison import SCHEMA as OPEN_UNIT_V1_SCHEMA
from popper.research.proof_bundle import compile_proof_bundle, verify_proof_bundle
from popper.research.runtime_facade import OPEN_PLANNING_PROTOCOL

SPLIT_POLICY = {"schema": "dev-diag-select/v1", "diag_ratio": 0.5, "seed": 20261224}

# Deliberately contains NO hint/cheat comments so a live LLM must discover
# the missing nonlinear term from DIAG-* residual/feature-error attribution.
BASE_MODEL_SOURCE = '''"""Scalar predictor for M4-3 open code evolution benchmark."""
import argparse
import json
from pathlib import Path


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def predict_row(row, mode):
    x = row["x"]
    if mode == "zero":
        return 0.0
    if mode == "linear_partial":
        return 1.0 * x
    return 0.5 * x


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

OFFLINE_EVOLVED_MODEL_SOURCE = BASE_MODEL_SOURCE.replace(
    '    if mode == "linear_partial":\n        return 1.0 * x',
    '    if mode == "linear_partial":\n        return 1.0 * x + 4.0 * (x ** 2)',
)


def build_v3_project(project: Path) -> dict[str, Any]:
    if project.exists():
        shutil.rmtree(project)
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
            if prefix == "diagnostic":
                x = rng.uniform(-0.5, 0.5)
            else:
                x = (2.0 + rng.uniform(0.2, 1.2)) * (1 if i % 2 == 0 else -1)
            y = 1.0 * x + 4.0 * (x ** 2) + rng.gauss(0.0, 0.02)
            rows.append({"id": rid, "x": x, "y": y})
            groups[rid] = rid
            if split == "dev":
                proto_features[rid] = [x, abs(x), x ** 2]
        return rows

    write_json(project / "train.json", make_rows("train", 24, ["fitting"]))
    write_json(project / "dev.json", make_rows("dev", 40, ["diagnostic", "transport"]))
    write_json(project / "test.json", make_rows("test", 24, ["confirmation"]))
    write_json(project / "oracle-private.json", {"generator": "m4-3-sealed-oracle"})

    baseline = {"mode": "zero"}
    cand_v1 = {"mode": "linear_partial"}
    candidates = [cand_v1] + [{"mode": f"linear_alt_{i}"} for i in range(1, 4)]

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
        "bootstrap_seed": 101,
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
            {
                "scope_id": "dev",
                "label": "Combined development data",
                "role": "diagnostic",
                "split": "dev",
                "applicability": "Combined registered environments; excluded from candidate selection",
            },
            {
                "scope_id": "dev:slice:s7",
                "label": "Diagnostic environment A (small |x|)",
                "role": "diagnostic",
                "split": "dev",
                "applicability": "Registered diagnostic observations in environment A",
            },
            {
                "scope_id": "dev:slice:s9",
                "label": "Primary environment B (shifted large |x|)",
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

    spec = {
        "name": "m4-3-v3-open-evolution",
        "objective": (
            "Reduce MAE on primary scope dev:slice:s9 (transport-) by inspecting "
            "DIAG-* residual/feature-error attribution after running a candidate and "
            "proposing a real code-level evolution of model.py via evolve_hypothesis."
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
                "multiplicity_penalty": {"c": 1.0},
            },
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
        "budget": len(candidates),
        "timeout_seconds": 30,
        "min_improvement": 0.05,
        "provenance_files": ["judgment-protocol.json"],
        "analysis_slices": [
            {"slice_id": "s9", "rule": {"kind": "id_prefix", "value": "transport-"}},
            {"slice_id": "s7", "rule": {"kind": "id_prefix", "value": "diagnostic-"}},
        ],
        "analysis_slice_splits": ["dev"],
        "dev_split_policy": SPLIT_POLICY,
    }
    write_json(project / "experiment.json", spec)
    write_json(project / "judgment-protocol.json", protocol)
    return {"hid_base": hid_base, "hid_v1": hid_v1}


def make_offline_callable(hid_v1: str):
    step = {"n": 0}

    def planner(_prompt: str, request: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        step["n"] += 1
        ctx = request.get("context") if isinstance(request.get("context"), dict) else request
        if step["n"] == 1:
            return {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": hid_v1,
                    "rationale": "Run initial linear_partial candidate to collect OBS-* and DIAG-* residuals.",
                    "evidence_refs": [],
                },
                "assessment": None,
            }
        if step["n"] == 2:
            obs_ids = [
                ref
                for ev in ctx.get("raw_evidence", [])
                if ev.get("hypothesis_id") == hid_v1
                for ref in (ev.get("evidence_refs") or [])
                if isinstance(ref, str) and ref.startswith("OBS-")
            ]
            diag_ids = [
                d.get("diag_id") or d.get("diagnostic_id") or d.get("id")
                for d in (ctx.get("diagnostics") or {}).get("entries", [])
                if d.get("diag_id") or d.get("diagnostic_id") or d.get("id")
            ]
            return {
                "action": {
                    "kind": "evolve_hypothesis",
                    "parent_hypothesis_id": hid_v1,
                    "mechanism": "Add quadratic x^2 term to capture large-magnitude transport residuals identified by DIAG-*.",
                    "applicability": "Primary scope dev:slice:s9 and confirmation",
                    "predictions": ["Relative MAE improvement > 0.05 on dev:slice:s9 and confirmation"],
                    "rationale": "DIAG-* shows strong x_sq feature error signal on transport- slice.",
                    "evidence_refs": obs_ids[:1],
                    "diagnostic_refs": diag_ids[:1],
                    "code_edits": [
                        {
                            "path": "model.py",
                            "replacement": OFFLINE_EVOLVED_MODEL_SOURCE,
                        }
                    ],
                },
                "assessment": None,
            }
        obs_ids = [
            ref
            for ev in ctx.get("raw_evidence", [])
            for ref in (ev.get("evidence_refs") or [])
            if isinstance(ref, str) and ref.startswith("OBS-")
        ]
        return {
            "action": {
                "kind": "stop_planning",
                "rationale": "Evolved quadratic hypothesis achieved strong dev_select MAE reduction; ready to freeze and confirm.",
                "evidence_refs": obs_ids[-1:],
            },
            "assessment": None,
        }

    return planner


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run M4-3 research-runtime/v3 open code evolution smoke test.")
    parser.add_argument("--out", type=Path, default=ROOT / ".acceptance" / "live-v3-open-evolution-smoke")
    parser.add_argument("--offline-smoke", action="store_true", help="Run deterministic offline smoke (zero API calls).")
    parser.add_argument("--base-url", default=os.environ.get("POPPER_CHAT_BASE_URL") or None)
    parser.add_argument("--model", default=os.environ.get("POPPER_CHAT_MODEL") or "qwen3.8-flash")
    parser.add_argument("--max-experiments", type=int, default=4)
    parser.add_argument("--max-decisions", type=int, default=8)
    args = parser.parse_args(argv)

    if not sandbox.available():
        print(json.dumps({"ok": False, "error": "OS sandbox backend is unavailable; v3 open evolution requires sandboxed=True."}, ensure_ascii=False))
        return 2

    if not args.offline_smoke and not os.environ.get("POPPER_API_KEY"):
        print(json.dumps({"ok": False, "error": "POPPER_API_KEY is required for live mode (or pass --offline-smoke)."}, ensure_ascii=False))
        return 2
    if not args.offline_smoke and not args.base_url:
        print(json.dumps({"ok": False, "error": "--base-url or POPPER_CHAT_BASE_URL is required for live mode."}, ensure_ascii=False))
        return 2

    out = args.out.resolve()
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    project = out / "project"
    run_dir = out / "research"
    bundle_zip = out / "proof-bundle.zip"

    info = build_v3_project(project)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=10)
    ctrl = ResearchController(run_dir)

    budget = None
    try:
        rt = ctrl.planning_runtime(
            session_id="m4-3-v3-open-evo",
            profile="evidence_driven",
            max_experiments=args.max_experiments,
            max_decisions=args.max_decisions,
        )
        if args.offline_smoke:
            client: Any = make_offline_callable(info["hid_v1"])
        else:
            from popper.request_lifecycle import RequestLimits
            from popper.transport.pydantic_planner import PydanticPlannerClient

            budget = ModelRequestBudget(
                out / "model-calls.sqlite",
                global_tokens=200000,
                global_calls=10,
                scope="m4-3-v3-open-evo",
                scope_tokens=200000,
                scope_calls=10,
                unknown_usage_policy="reserve",
            )
            client = PydanticPlannerClient(
                args.base_url,
                args.model,
                diagnostics_dir=out / "diagnostics",
                request_budget=budget,
                request_limits=RequestLimits(total_timeout=180.0, read_timeout=90.0),
            )

        outcome = rt.run(client, sandboxed=True)
        diags = load_diagnostics(run_dir)
        evolved = [
            {
                "hypothesis_id": h.get("hypothesis_id") or h.get("id"),
                "version": h.get("version"),
                "parent_hypothesis_id": h.get("parent_hypothesis_id"),
                "revision_id": h.get("revision_id"),
                "changed_statement_lines": h.get("changed_statement_lines"),
            }
            for h in ctrl.store.list("hypothesis")
            if str(h.get("hypothesis_id") or h.get("id") or "").startswith("H-evo-")
        ]

        finalist = outcome.get("finalist")
        confirmed = None
        bundle_export = None
        bundle_verify = None
        if finalist:
            ctrl.prepare_registered_selection()
            confirmed = ctrl.confirm(sandboxed=True)
            bundle_export = compile_proof_bundle(run_dir, bundle_zip, format="zip")
            bundle_verify = verify_proof_bundle(bundle_zip)

        report = {
            "ok": bool(
                outcome.get("planner", {}).get("status") == "stopped"
                and len(evolved) > 0
                and confirmed is not None
                and bundle_verify is not None
                and bundle_verify.get("ok") is True
            ),
            "mode": "offline_smoke" if args.offline_smoke else "live_llm",
            "model": None if args.offline_smoke else args.model,
            "base_url": None if args.offline_smoke else args.base_url,
            "out_dir": str(out),
            "planner": outcome.get("planner"),
            "executions": len(outcome.get("development", {}).get("executions", [])),
            "evolved_count": len(evolved),
            "evolved_hypotheses": evolved,
            "diagnostic_ids": [d.get("diag_id") or d.get("diagnostic_id") or d.get("id") for d in diags],
            "finalist": finalist,
            "confirmed_phase": confirmed.get("phase") if confirmed else None,
            "confirmed_claims": [
                {
                    "claim_id": c.get("id") or c.get("claim_id"),
                    "hypothesis_id": c.get("hypothesis_id"),
                    "status": c.get("status"),
                    "scientific_status": c.get("scientific_status"),
                }
                for c in (confirmed.get("claims") or [])
            ] if confirmed else [],
            "proof_bundle_compiled": bool(bundle_export and bundle_export.get("status") == "compiled"),
            "proof_bundle_verified": bool(bundle_verify and bundle_verify.get("ok")),
            "holdout_labels_excluded": bool(bundle_verify and bundle_verify.get("holdout_labels_excluded")),
            "rejected_records": len(rt.records("model_response_rejected")),
            "accepted_records": len(rt.records("model_output_accepted")),
            "store_integrity_ok": bool(ctrl.store.verify().get("ok")),
            "usage_scope": budget.snapshot().get("scope") if budget is not None else None,
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1
    finally:
        if budget is not None:
            budget.close()
        ctrl.close()


if __name__ == "__main__":
    raise SystemExit(main())
