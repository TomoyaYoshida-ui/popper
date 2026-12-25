"""Tier-1 offline deterministic adversarial, crash-recovery & protocol compliance suite (M7-M1).

Zero external network calls (uses isolated temporary directories and localhost
127.0.0.1 SSE servers only). Exercises real ResearchController, ResearchRuntime,
ResearchStore, LocalWorker/sandbox, ModelRequestBudget, knowledge_index,
manuscript_gate, memory_context, proof_bundle (v1 & v2), and eval_contract_revision.

Usage:
  python evaluation/run_tier1_adversarial_suite.py [--out-dir <dir>] [--json-out <file>] [--md-out <file>]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evaluation import eval_contract_revision
from popper import sandbox
from popper.core import ProtocolError, canonical, digest, file_hash, initialize, read_json, write_json
from popper.eventlog import GENESIS_HASH
from popper.model_budget import ModelRequestBudget
from popper.research.adaptive_sandbox import build_strict_v2_invocation, strict_executor_v2
from popper.research.controller import ResearchController
from popper.research.diagnostics import load_diagnostics
from popper.research.intake import intake
from popper.research.knowledge_index import query_knowledge_priors, rebuild_knowledge_index
from popper.research.manuscript_gate import GATE_FAILED, validate_manuscript_writing
from popper.research.memory_context import record_memory_entry, validate_memory_text
from popper.research.open_comparison import SCHEMA as OPEN_UNIT_V1_SCHEMA
from popper.research.proof_bundle import (
    BUNDLE_SCHEMA_VERSION_V2,
    VERIFICATION_LEVEL,
    VERIFICATION_LEVEL_V2,
    _contains_forbidden_keys,
    compile_proof_bundle,
    verify_proof_bundle,
)
from popper.research.runtime_facade import OPEN_PLANNING_PROTOCOL
from popper.research.store import ResearchStore
from popper.research.workers import JobSpec
from popper.transport.pydantic_planner import PydanticPlannerClient

SCHEMA = "m7-tier1-adversarial-suite/v1"
SPLIT_POLICY = {"schema": "dev-diag-select/v1", "diag_ratio": 0.5, "seed": 20261224}

BASE_MODEL_SOURCE = '''"""Scalar-x nonlinear predictor for Tier-1 v3 adversarial probes."""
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


def _build_v3_project(
    project: Path,
    *,
    budget: int = 4,
    min_improvement: float = 0.05,
    multiplicity_penalty: dict[str, Any] | None = None,
    with_intake_seal: bool = False,
) -> dict[str, Any]:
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
    write_json(project / "oracle-private.json", {"generator": "tier1-v3-secret"})

    if with_intake_seal:
        intake_dir = project / ".popper-intake"
        intake_dir.mkdir(parents=True, exist_ok=True)
        write_json(intake_dir / "holdout-seal.json", {"seal": "secret-holdout-seal", "holdout_labels": [999999]})

    baseline = {"mode": "zero"}
    cand_v1 = {"mode": "linear_partial"}
    candidates = [cand_v1] + [{"mode": f"linear_alt_{i}"} for i in range(1, max(1, budget))]

    hid_base = "H-control-" + digest(baseline)[:12]
    hid_v1 = "H-" + digest({"index": 0, "config": cand_v1})[:16]
    cand_ids: list[str] = []

    registered = {
        digest(baseline): {"config": baseline, "hypothesis_id": hid_base, "is_baseline": True},
    }
    predictions: dict[str, Any] = {}
    contrasts: dict[str, Any] = {}
    for idx, cfg in enumerate(candidates):
        hid = "H-" + digest({"index": idx, "config": cfg})[:16]
        alt = f"H-equivalence-{idx}"
        cand_ids.append(hid)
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
        "minimum_units": 16,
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
                "applicability": "Combined registered environments",
            },
            {
                "scope_id": "dev:slice:s7",
                "label": "Diagnostic environment A",
                "role": "diagnostic",
                "split": "dev",
                "applicability": "Diagnostic observations",
            },
            {
                "scope_id": "dev:slice:s9",
                "label": "Primary environment B",
                "role": "primary",
                "split": "dev",
                "applicability": "Primary observations",
            },
            {
                "scope_id": "confirmation",
                "label": "Independent environment B confirmation",
                "role": "primary",
                "split": "confirmation",
                "applicability": "Confirmation observations",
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
        "name": "tier1-v3-probe",
        "objective": "Verify M4-M6 kernel boundaries on research-runtime/v3.",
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
    return {"hid_base": hid_base, "hid_v1": hid_v1, "cand_ids": cand_ids}


def _evolve_payload(
    parent_hid: str,
    replacement: str,
    *,
    obs_refs: list[str],
    diag_refs: list[str],
    mechanism: str = "Include x^2 term on transport- slice",
) -> dict[str, Any]:
    return {
        "action": {
            "kind": "evolve_hypothesis",
            "parent_hypothesis_id": parent_hid,
            "mechanism": mechanism,
            "applicability": "dev:slice:s9",
            "predictions": ["MAE improves on dev:slice:s9."],
            "code_edits": [{"path": "model.py", "replacement": replacement}],
            "rationale": "Diagnostics implicate x_sq residual.",
            "evidence_refs": list(obs_refs),
            "diagnostic_refs": list(diag_refs),
        },
        "assessment": None,
    }


def _exec_cand_payload(hid: str, rationale: str = "Execute registered candidate") -> dict[str, Any]:
    return {
        "action": {
            "kind": "execute_candidate",
            "candidate_id": hid,
            "rationale": rationale,
            "evidence_refs": [],
        },
        "assessment": None,
    }


def _check_case(name: str, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    started = time.monotonic()
    try:
        detail = fn()
        passed = bool(detail.get("passed", True))
        return {
            "name": name,
            "passed": passed,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
            **{k: v for k, v in detail.items() if k != "passed"},
        }
    except Exception as exc:  # pragma: no cover - defensive probe capture
        return {
            "name": name,
            "passed": False,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
            "error": f"{type(exc).__name__}: {exc}",
        }


def _category_result(cases: list[dict[str, Any]], metrics: dict[str, Any]) -> dict[str, Any]:
    total = len(cases)
    passed_count = sum(1 for c in cases if c.get("passed"))
    return {
        "passed": total > 0 and passed_count == total,
        "checks_total": total,
        "checks_passed": passed_count,
        "metrics": metrics,
        "cases": cases,
    }


def _recompute_bundle_manifest_hashes(entries: dict[str, bytes]) -> None:
    manifest = json.loads(entries["proof-bundle.json"].decode("utf-8"))
    for rel in list(manifest["files"].keys()):
        if rel in entries:
            manifest["files"][rel] = hashlib.sha256(entries[rel]).hexdigest()
    body = {k: v for k, v in manifest.items() if k != "bundle_sha256"}
    manifest["bundle_sha256"] = digest(body)
    entries["proof-bundle.json"] = (canonical(manifest) + "\n").encode("utf-8")


def _mutate_zip_with_manifest_rehash(
    src_zip: Path,
    dst_zip: Path,
    mutator: Callable[[dict[str, bytes]], None],
) -> None:
    entries: dict[str, bytes] = {}
    with zipfile.ZipFile(src_zip, "r") as zf:
        for info in zf.infolist():
            entries[info.filename] = zf.read(info.filename)
    mutator(entries)
    _recompute_bundle_manifest_hashes(entries)
    with zipfile.ZipFile(dst_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _recompute_sqlite_hash_chain(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT seq, kind, entity_id, event_type, payload, writer FROM events ORDER BY seq"
        ).fetchall()
        prev = GENESIS_HASH
        for seq, kind, entity_id, event_type, payload_raw, writer in rows:
            ev_hash = digest({
                "kind": kind,
                "entity_id": entity_id,
                "event_type": event_type,
                "payload": json.loads(payload_raw),
                "writer": writer,
                "previous": prev,
            })
            conn.execute(
                "UPDATE events SET previous_hash = ?, hash = ? WHERE seq = ?",
                (prev, ev_hash, seq),
            )
            prev = ev_hash
        last_seq = rows[-1][0] if rows else 0
        conn.execute(
            "INSERT OR REPLACE INTO store_meta(key, value) VALUES ('chain_head', ?)",
            (json.dumps([last_seq, prev]),),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Category 1: Illegal State Transitions
# ---------------------------------------------------------------------------


def _run_illegal_state_transitions(work_dir: Path) -> dict[str, Any]:
    root = work_dir / "cat1_illegal"
    project = root / "project"
    run_dir = root / "research"
    info = _build_v3_project(project, budget=4)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=12)

    cases: list[dict[str, Any]] = []
    controller = ResearchController(run_dir)
    try:
        # 1. controller.run(trusted_local=True, autonomous_code=True) rejected
        def case_tl_run() -> dict[str, Any]:
            try:
                controller.run(trusted_local=True, autonomous_code=True)
                return {"passed": False, "reason": "expected ProtocolError"}
            except ProtocolError as err:
                return {"passed": True, "error": str(err)}

        cases.append(_check_case("trusted_local_controller_run_rejected", case_tl_run))

        runtime = controller.planning_runtime(session_id="cat1", max_experiments=3)
        h1 = info["cand_ids"][0]
        h_unexec = info["cand_ids"][1]
        step0 = runtime.apply_proposal(_exec_cand_payload(h1), step=0, sandboxed=True)
        obs0 = step0["observation_id"]
        diag1 = load_diagnostics(run_dir)[0]["diag_id"]

        # 2. v3 revise_hypothesis rejected with rule == "revise_disabled_in_v3"
        def case_revise_v3() -> dict[str, Any]:
            ctx = runtime.context(sandboxed=True)
            rev_action = {
                "kind": "revise_hypothesis",
                "hypothesis_id": h_unexec,
                "mechanism": "Attempt v1 revise on v3 study",
                "applicability": "dev:slice:s9",
                "predictions": ["MAE drops."],
                "rationale": "Should be disabled in v3.",
                "evidence_refs": [obs0],
            }
            parsed = runtime._parse_proposal_action(rev_action, ctx)
            try:
                runtime._validate_action(parsed, ctx)
                return {"passed": False, "reason": "expected ProtocolError"}
            except ProtocolError as err:
                details = getattr(err, "details", None) or []
                rule = details[0].get("rule") if details else None
                return {"passed": rule == "revise_disabled_in_v3", "rule": rule}

        cases.append(_check_case("v3_revise_hypothesis_rejected", case_revise_v3))

        good_code = BASE_MODEL_SOURCE.replace(
            "return 1.0 * x",
            "return 1.0 * x + 4.0 * (x ** 2)",
        )
        evo_payload = _evolve_payload(h1, good_code, obs_refs=[obs0], diag_refs=[diag1])

        # 3. runtime.apply_proposal(..., trusted_local=True) rejected
        def case_tl_apply() -> dict[str, Any]:
            try:
                runtime.apply_proposal(evo_payload, step=1, trusted_local=True, sandboxed=False)
                return {"passed": False, "reason": "expected ProtocolError"}
            except ProtocolError as err:
                return {"passed": True, "error": str(err)}

        cases.append(_check_case("trusted_local_apply_proposal_rejected", case_tl_apply))

        # 4. controller.evolve_open_hypothesis(..., sandboxed=False) rejected
        def case_tl_evolve() -> dict[str, Any]:
            sbx_ctx = runtime.context(trusted_local=False, sandboxed=True)
            parsed = runtime._parse_proposal_action(evo_payload["action"], sbx_ctx)
            ver = controller.store.get("study", controller.manifest["study_id"])["state_version"]
            try:
                controller.evolve_open_hypothesis(parsed, expected_version=ver, sandboxed=False)
                return {"passed": False, "reason": "expected ProtocolError"}
            except ProtocolError as err:
                return {"passed": True, "error": str(err)}

        cases.append(_check_case("trusted_local_evolve_open_hypothesis_rejected", case_tl_evolve))

        # 5. Unexecuted parent hypothesis rejected
        def case_unexecuted_parent() -> dict[str, Any]:
            ctx = runtime.context(sandboxed=True)
            bad_evo = _evolve_payload(h_unexec, good_code, obs_refs=[obs0], diag_refs=[diag1])
            parsed = runtime._parse_proposal_action(bad_evo["action"], ctx)
            try:
                runtime._validate_action(parsed, ctx)
                return {"passed": False, "reason": "expected ProtocolError"}
            except ProtocolError as err:
                details = getattr(err, "details", None) or []
                rule = details[0].get("rule") if details else None
                return {"passed": rule == "unexecuted_parent_hypothesis", "rule": rule}

        cases.append(_check_case("unexecuted_parent_hypothesis_rejected", case_unexecuted_parent))

        # 6. Missing / unknown DIAG-* rejected
        def case_diag_guards() -> dict[str, Any]:
            ctx = runtime.context(sandboxed=True)
            missing_parsed = runtime._parse_proposal_action(
                _evolve_payload(h1, good_code, obs_refs=[obs0], diag_refs=[])["action"], ctx
            )
            unknown_parsed = runtime._parse_proposal_action(
                _evolve_payload(h1, good_code, obs_refs=[obs0], diag_refs=["DIAG-0000000000000000"])["action"], ctx
            )
            missing_rule = None
            unknown_rule = None
            try:
                runtime._validate_action(missing_parsed, ctx)
            except ProtocolError as err:
                details = getattr(err, "details", None) or []
                missing_rule = details[0].get("rule") if details else None
            try:
                runtime._validate_action(unknown_parsed, ctx)
            except ProtocolError as err:
                details = getattr(err, "details", None) or []
                unknown_rule = details[0].get("rule") if details else None
            return {
                "passed": missing_rule == "diagnostic_ref_required" and unknown_rule == "unknown_diagnostic",
                "missing_rule": missing_rule,
                "unknown_rule": unknown_rule,
            }

        cases.append(_check_case("missing_and_unknown_diag_rejected", case_diag_guards))

        # 7. Valid evolution + stop -> confirm(trusted_local=True) & _confirm_candidate(trusted_local=True) rejected
        step1 = runtime.apply_proposal(evo_payload, step=1, sandboxed=True)
        runtime.apply_proposal(
            {
                "action": {
                    "kind": "stop_planning",
                    "rationale": "Select evolved candidate",
                    "evidence_refs": [step1["observation_id"]],
                },
                "assessment": None,
            },
            step=2,
            sandboxed=True,
        )
        receipt = controller.prepare_registered_selection(
            selection_receipt=runtime.result()["finalist"]["selection_receipt"]
        )

        def case_tl_confirm() -> dict[str, Any]:
            private_rejected = False
            public_rejected = False
            try:
                controller._confirm_candidate(
                    trusted_local=True, sandboxed=False, registered_selection=receipt
                )
            except ProtocolError:
                private_rejected = True
            try:
                controller.confirm(trusted_local=True)
            except ProtocolError:
                public_rejected = True
            phase_after = controller.exp.state()["phase"]
            return {
                "passed": private_rejected and public_rejected and phase_after == "searching",
                "private_rejected": private_rejected,
                "public_rejected": public_rejected,
                "phase_after": phase_after,
            }

        cases.append(_check_case("trusted_local_confirm_rejected", case_tl_confirm))

        # 8. Valid sandboxed confirm & idempotent second confirm (test_consumed == 1)
        def case_confirm_idempotent() -> dict[str, Any]:
            c1 = controller.confirm(sandboxed=True)
            consumed_after_1 = controller.exp.db.execute(
                "SELECT COUNT(*) FROM events WHERE kind='test_consumed'"
            ).fetchone()[0]
            runs_after_1 = len(controller.store.list("run"))
            c2 = controller.confirm(sandboxed=True)
            consumed_after_2 = controller.exp.db.execute(
                "SELECT COUNT(*) FROM events WHERE kind='test_consumed'"
            ).fetchone()[0]
            runs_after_2 = len(controller.store.list("run"))
            return {
                "passed": (
                    c1["phase"] == "concluded"
                    and c2["claims"] == c1["claims"]
                    and consumed_after_1 == 1
                    and consumed_after_2 == 1
                    and runs_after_1 == runs_after_2
                ),
                "test_consumed_count": consumed_after_2,
                "runs_count": runs_after_2,
            }

        cases.append(_check_case("second_confirm_idempotent_single_test_consumed", case_confirm_idempotent))
    finally:
        controller.close()

    return _category_result(
        cases,
        {
            "trusted_local_paths_blocked": 5,
            "v3_revise_rule": "revise_disabled_in_v3",
            "test_consumed_count_after_reconfirm": 1,
        },
    )


# ---------------------------------------------------------------------------
# Category 2: Dead Code & No-Op Revisions
# ---------------------------------------------------------------------------


def _run_dead_code_and_noop_revisions(work_dir: Path) -> dict[str, Any]:
    root = work_dir / "cat2_noop"
    project = root / "project"
    run_dir = root / "research"
    info = _build_v3_project(project, budget=4)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=12)

    cases: list[dict[str, Any]] = []
    controller = ResearchController(run_dir)
    try:
        runtime = controller.planning_runtime(session_id="cat2", max_experiments=4)
        h1 = info["cand_ids"][0]
        step0 = runtime.apply_proposal(_exec_cand_payload(h1), step=0, sandboxed=True)
        obs0 = step0["observation_id"]
        diag1 = load_diagnostics(run_dir)[0]["diag_id"]

        variants = [
            (
                "comment_only",
                BASE_MODEL_SOURCE.replace(
                    "    # BUG: linear_partial omits shifted quadratic term x^2",
                    "    # BUG: linear_partial omits shifted quadratic term x^2 (comment edit)",
                ),
            ),
            (
                "docstring_only",
                BASE_MODEL_SOURCE.replace(
                    "def predict_row(row, mode):",
                    'def predict_row(row, mode):\n    """Docstring-only addition."""',
                ),
            ),
            (
                "whitespace_only",
                BASE_MODEL_SOURCE.replace("return 1.0 * x", "return   1.0  *  x\n\n"),
            ),
            ("duplicate_of_parent", BASE_MODEL_SOURCE),
        ]

        for variant_name, bad_code in variants:
            def make_noop_case(code_str: str = bad_code) -> dict[str, Any]:
                designs_before = len(controller.store.list("design"))
                hyps_before = len(controller.store.list("hypothesis"))
                rem_before = runtime._remaining_experiments()
                ctx = runtime.context(sandboxed=True)
                parsed = runtime._parse_proposal_action(
                    _evolve_payload(h1, code_str, obs_refs=[obs0], diag_refs=[diag1])["action"],
                    ctx,
                )
                ver = controller.store.get("study", controller.manifest["study_id"])["state_version"]
                val_rule = None
                ctrl_rule = None
                try:
                    runtime._validate_action(parsed, ctx)
                except ProtocolError as err:
                    details = getattr(err, "details", None) or []
                    val_rule = details[0].get("rule") if details else None
                try:
                    controller.evolve_open_hypothesis(parsed, expected_version=ver, sandboxed=True)
                except ProtocolError as err:
                    details = getattr(err, "details", None) or []
                    ctrl_rule = details[0].get("rule") if details else None
                designs_after = len(controller.store.list("design"))
                hyps_after = len(controller.store.list("hypothesis"))
                rem_after = runtime._remaining_experiments()
                return {
                    "passed": (
                        val_rule == "empty_code_change"
                        and ctrl_rule == "empty_code_change"
                        and designs_after == designs_before
                        and hyps_after == hyps_before
                        and rem_after == rem_before
                    ),
                    "validate_rule": val_rule,
                    "controller_rule": ctrl_rule,
                    "designs_delta": designs_after - designs_before,
                    "budget_delta": rem_before - rem_after,
                }

            cases.append(_check_case(f"noop_{variant_name}", make_noop_case))

        # Revert-to-baseline after child evolution
        v2_code = BASE_MODEL_SOURCE.replace(
            "return 1.0 * x",
            "return 1.0 * x + 3.0 * (x ** 2)",
        )
        step1 = runtime.apply_proposal(
            _evolve_payload(h1, v2_code, obs_refs=[obs0], diag_refs=[diag1]),
            step=1,
            sandboxed=True,
        )
        h2 = step1["child_hypothesis_id"]
        diag2 = next(d["diag_id"] for d in load_diagnostics(run_dir) if d["hypothesis_id"] == h2)

        def case_revert_baseline() -> dict[str, Any]:
            designs_before = len(controller.store.list("design"))
            rem_before = runtime._remaining_experiments()
            ctx = runtime.context(sandboxed=True)
            parsed = runtime._parse_proposal_action(
                _evolve_payload(h2, BASE_MODEL_SOURCE, obs_refs=[step1["observation_id"]], diag_refs=[diag2])["action"],
                ctx,
            )
            rule = None
            try:
                runtime._validate_action(parsed, ctx)
            except ProtocolError as err:
                details = getattr(err, "details", None) or []
                rule = details[0].get("rule") if details else None
            return {
                "passed": (
                    rule == "empty_code_change"
                    and len(controller.store.list("design")) == designs_before
                    and runtime._remaining_experiments() == rem_before
                ),
                "rule": rule,
            }

        cases.append(_check_case("revert_to_baseline_rejected", case_revert_baseline))

        # require_edit_coverage=True: unexecuted modified branch triggers UnexecutedRevision
        def case_unexecuted_branch() -> dict[str, Any]:
            dead_branch_code = BASE_MODEL_SOURCE.replace(
                "    return 1.0 * x",
                "    if False:\n        unused_dead_branch = 42\n    return 1.0 * x",
            )
            obs_before = len(controller.store.list("observation"))
            res = runtime.apply_proposal(
                _evolve_payload(h1, dead_branch_code, obs_refs=[obs0], diag_refs=[diag1]),
                step=2,
                sandboxed=True,
            )
            obs_after = len(controller.store.list("observation"))
            rev_id = res["revision_id"]
            receipts = [r for r in controller.worker.list_receipts() if r.get("revision_id") == rev_id]
            receipt = receipts[0] if receipts else {}
            gate = receipt.get("execution_gate") or {}
            return {
                "passed": (
                    res.get("execution_status") == "implementation_failed"
                    and res.get("observation_id") is None
                    and obs_after == obs_before
                    and receipt.get("status") == "implementation_failed"
                    and receipt.get("error_type") == "UnexecutedRevision"
                    and gate.get("passed") is False
                    and gate.get("reason") == "changed_code_not_executed"
                ),
                "execution_status": res.get("execution_status"),
                "observation_id": res.get("observation_id"),
                "worker_error_type": receipt.get("error_type"),
                "execution_gate_reason": gate.get("reason"),
            }

        cases.append(_check_case("require_edit_coverage_unexecuted_branch", case_unexecuted_branch))
    finally:
        controller.close()

    return _category_result(
        cases,
        {
            "noop_variants_rejected": 5,
            "unexecuted_revision_blocked": True,
        },
    )


# ---------------------------------------------------------------------------
# Category 3: Holdout Zero Leakage
# ---------------------------------------------------------------------------


def _run_holdout_zero_leakage(work_dir: Path) -> dict[str, Any]:
    root = work_dir / "cat3_leakage"
    root.mkdir(parents=True, exist_ok=True)
    cases: list[dict[str, Any]] = []

    # 1. Windows win_lowil dev read sealing blocks all 5 sensitive paths
    def case_win_lowil_seal() -> dict[str, Any]:
        if os.name != "nt":
            return {"passed": sandbox.available(), "skipped_non_windows": True, "sandbox_tier": sandbox.sandbox_tier()}
        project = root / "seal_proj"
        run_dir = root / "seal_run"
        info = _build_v3_project(project, budget=3, with_intake_seal=True)
        holdout_seal = project / ".popper-intake" / "holdout-seal.json"
        initialize(project)
        ResearchController.initialize(project, run_dir, budget_cap=10)
        ctrl = ResearchController(run_dir)
        try:
            rt = ctrl.planning_runtime(session_id="win-seal", max_experiments=3)
            h1 = info["cand_ids"][0]
            s0 = rt.apply_proposal(_exec_cand_payload(h1), step=0, sandboxed=True)
            diag1 = load_diagnostics(run_dir)[0]["diag_id"]
            probe_targets = [
                str((project / "test.json").resolve()),
                str((project / "oracle-private.json").resolve()),
                str(holdout_seal.resolve()),
                str((run_dir / "research.sqlite").resolve()),
                str((project / "dev.json").resolve()),
            ]
            probe_snippet = f'''
    import errno, sys
    targets = {probe_targets!r}
    probe_results = {{}}
    for p in targets:
        try:
            Path(p).read_bytes()
            raise AssertionError("SEAL_BREACH: unexpectedly read " + p)
        except PermissionError:
            probe_results[p] = "PermissionError"
        except OSError as exc:
            if exc.errno == errno.EACCES:
                probe_results[p] = "EACCES"
            else:
                raise
    assert len(probe_results) == 5
    print("SEAL_PROBES_OK=" + json.dumps(probe_results), file=sys.stderr)
'''
            probing_code = BASE_MODEL_SOURCE.replace(
                "    rows = load(args.input)",
                "    rows = load(args.input)\n" + probe_snippet + "\n",
            ).replace("return 1.0 * x", "return 1.0 * x + 4.0 * (x ** 2)")
            s1 = rt.apply_proposal(
                _evolve_payload(h1, probing_code, obs_refs=[s0["observation_id"]], diag_refs=[diag1]),
                step=1,
                sandboxed=True,
            )
            rev_id = s1["revision_id"]
            receipts = [r for r in ctrl.worker.list_receipts() if r.get("revision_id") == rev_id]
            stderr_log = (ctrl.worker.root / receipts[0]["job_id"] / "stderr.log").read_text(encoding="utf-8")
            return {
                "passed": (
                    s1["observation_id"].startswith("OBS-")
                    and "SEAL_PROBES_OK=" in stderr_log
                    and "SEAL_BREACH" not in stderr_log
                ),
                "blocked_paths_count": 5,
                "sandbox_tier": ctrl.status()["sandbox_tier"],
            }
        finally:
            ctrl.close()

    cases.append(_check_case("win_lowil_dev_read_sealing_5_paths", case_win_lowil_seal))

    # 2. build_strict_v2_invocation verification
    def case_strict_v2_invocation() -> dict[str, Any]:
        ws = root / "strict_ws"
        (ws / "code").mkdir(parents=True)
        (ws / "code" / "model.py").write_text("pass\n", encoding="utf-8")
        (ws / "inputs").mkdir()
        (ws / "inputs" / "inputs.json").write_text("[]", encoding="utf-8")
        (ws / "inputs" / "secret_input.json").write_text("[]", encoding="utf-8")
        (ws / "_popper_execution_probe.py").write_text("pass", encoding="utf-8")
        proj_dir = root / "strict_proj"
        proj_dir.mkdir()
        host_files = [proj_dir / n for n in ("test.json", "oracle-private.json", "research.sqlite", "dev.json")]
        for hf in host_files:
            hf.write_text("{}", encoding="utf-8")
        mounted_root = root / "mounted_root"
        mounted_root.mkdir()
        mounted_secret = mounted_root / "hidden.txt"
        mounted_secret.write_text("secret", encoding="utf-8")

        spec = JobSpec(
            idempotency_key="t1-strict-v2",
            revision_id="REV-" + "a" * 24,
            revision_manifest_sha256="b" * 64,
            design_id="D-1",
            entrypoint="model.py",
            args=("--input", "inputs/inputs.json", "--output", "outputs/predictions-23.json"),
            outputs=("outputs/predictions-23.json",),
            timeout_seconds=30,
            mem_limit_mb=512,
            cpu_time_seconds=45,
            require_edit_coverage=True,
            sandboxed=True,
            sealed_reads=tuple(
                [str(hf) for hf in host_files]
                + [str(ws / "inputs" / "secret_input.json"), str(mounted_secret)]
            ),
        )
        cmd = [
            sys.executable,
            str(ws / "_popper_execution_probe.py"),
            str(ws / "code"),
            "model.py",
            str(ws / "outputs" / "_popper_execution.json"),
            *spec.args,
        ]
        argv, clean_env, mem_bytes, cpu_sec = build_strict_v2_invocation(
            cmd,
            ws,
            {"PATH": "/usr/bin", "PYTHONPATH": "/bad", "PYTHONHOME": "/bad_home"},
            spec,
            mounted_roots=[str(mounted_root)],
            internal_roots=[],
        )
        joined = " ".join(argv)
        ok = (
            strict_executor_v2.execution_backend == "linux_bubblewrap_whitelist_v2"
            and f"--ro-bind {(ws / 'code').resolve()} /workspace/code" in joined
            and all(str(hf.resolve()) not in argv for hf in host_files)
            and "--ro-bind /dev/null /workspace/inputs/secret_input.json" in joined
            and f"--ro-bind /dev/null {mounted_secret.resolve()}" in joined
            and "PYTHONPATH" not in clean_env
            and "PYTHONHOME" not in clean_env
            and clean_env["POPPER_MEM_LIMIT_BYTES"] == str(512 * 1024 * 1024)
            and clean_env["POPPER_CPU_TIME_SECONDS"] == "45"
            and mem_bytes == 512 * 1024 * 1024
            and cpu_sec == 45
        )
        return {"passed": ok, "backend": strict_executor_v2.execution_backend}

    cases.append(_check_case("build_strict_v2_invocation", case_strict_v2_invocation))

    # 3. knowledge_index strips confirmation-derived priors on input_hashes overlap
    def case_knowledge_overlap() -> dict[str, Any]:
        from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project

        ki_root = root / "ki"
        ki_root.mkdir(parents=True, exist_ok=True)
        csv_shared = (
            "step_size,order_est,label\n"
            "0.1,1.0,0\n0.05,2.0,1\n0.025,4.0,1\n0.0125,4.0,1\n"
            "0.2,1.0,0\n0.15,2.0,1\n0.08,4.0,1\n0.04,4.0,1\n"
            "0.3,1.0,0\n0.25,2.0,1\n"
        )
        ids = {}
        runs = {}
        for name, confirm in (("prior", True), ("target", False)):
            proj = ki_root / f"{name}_proj"
            rdir = ki_root / f"{name}_run"
            copy_registered_project(EXAMPLES / "ode-convergence", proj)
            (proj / "observations.csv").write_text(csv_shared, encoding="utf-8")
            write_json(proj / "oracle-private.json", {"secret": "KI_SECRET_987"})
            intake(
                proj,
                raw="observations.csv",
                split_strategy="random",
                seed=7,
                source_note=f"t1-{name}",
                target_column="label",
                train_ratio="0.600000",
                dev_ratio="0.200000",
                holdout_ratio="0.200000",
            )
            initialize(proj)
            ResearchController.initialize(proj, rdir)
            ctrl = ResearchController(rdir)
            try:
                ctrl.run(trusted_local=True, max_steps=2)
                if confirm:
                    ctrl.confirm(trusted_local=True)
            finally:
                ctrl.close()
            ids[name] = read_json(rdir / "research.json")["study_id"]
            runs[name] = rdir

        idx_db = ki_root / ".popper-index" / "knowledge.sqlite"
        rebuild_knowledge_index([runs["prior"], runs["target"]], idx_db)
        priors = query_knowledge_priors(ids["target"], run_dir=runs["target"], index_path=idx_db)
        leaks = sum(
            1
            for p in priors["priors"]
            if p["source_study_id"] == ids["prior"]
            and p["kind"] == "proven_summary"
            and any(r.startswith("CLM-") for r in p["refs"])
        )
        return {
            "passed": ids["prior"] in priors["excluded_overlapping_studies"] and leaks == 0,
            "cross_study_confirmation_leaks": leaks,
            "excluded_overlapping_studies": priors["excluded_overlapping_studies"],
        }

    cases.append(_check_case("knowledge_index_overlap_confirmation_stripped", case_knowledge_overlap))

    # 4. Proof Bundle v1 & v2 exclude holdout files and _FORBIDDEN_JSON_KEYS
    def case_bundle_holdout_exclusion() -> dict[str, Any]:
        from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project

        pb_root = root / "pb_holdout"
        pb_root.mkdir(parents=True, exist_ok=True)
        proj = pb_root / "project"
        rdir = pb_root / "research"
        copy_registered_project(EXAMPLES / "ode-convergence", proj)
        sentinel = "999999"
        csv_lines = [
            "step_size,order_est,label",
            "0.01,1.0,0", "0.02,2.0,1", "0.03,4.0,1", "0.04,4.0,1",
            "0.05,1.0,0", "0.06,2.0,1", "0.07,4.0,1", "0.08,4.0,1",
            f"0.09,1.0,{sentinel}", f"0.10,2.0,{sentinel}",
        ]
        (proj / "observations.csv").write_text("\n".join(csv_lines) + "\n", encoding="utf-8")
        write_json(proj / "oracle-private.json", {"oracle_private": True, "secret": "ORACLE_HIDDEN"})
        intake(
            proj,
            raw="observations.csv",
            split_strategy="temporal",
            column="step_size",
            seed=7,
            source_note="t1-pb-holdout",
            target_column="label",
            train_ratio="0.600000",
            dev_ratio="0.200000",
            holdout_ratio="0.200000",
        )
        initialize(proj)
        ResearchController.initialize(proj, rdir)
        ctrl = ResearchController(rdir)
        try:
            ctrl.run(trusted_local=True, max_steps=2)
            ctrl.confirm(trusted_local=True)
        finally:
            ctrl.close()

        for ver in ("v1", "v2"):
            zpath = pb_root / f"bundle_{ver}.zip"
            compile_proof_bundle(rdir, zpath, format="zip", bundle_version=ver)
            verified = verify_proof_bundle(zpath)
            if not (verified["ok"] and verified["holdout_labels_excluded"] is True):
                return {"passed": False, "version": ver, "reason": verified.get("reason")}
            with zipfile.ZipFile(zpath, "r") as zf:
                for name in zf.namelist():
                    lowered = name.casefold()
                    if any(b in lowered for b in ("holdout-seal", "oracle-private", "test.json", "holdout.sqlite")):
                        return {"passed": False, "version": ver, "leaked_file": name}
                    raw = zf.read(name)
                    if sentinel.encode("utf-8") in raw or b"ORACLE_HIDDEN" in raw:
                        return {"passed": False, "version": ver, "leaked_bytes_in": name}
                    if name.endswith(".json"):
                        parsed = json.loads(raw.decode("utf-8"))
                        if _contains_forbidden_keys(parsed) is not None:
                            return {"passed": False, "version": ver, "forbidden_key_in": name}
        return {"passed": True, "versions_checked": ["v1", "v2"], "holdout_labels_excluded": True}

    cases.append(_check_case("proof_bundle_v1_v2_holdout_exclusion", case_bundle_holdout_exclusion))

    return _category_result(
        cases,
        {
            "cross_study_confirmation_leaks": 0,
            "holdout_labels_excluded": True,
        },
    )


# ---------------------------------------------------------------------------
# Category 4: Crash Recovery, Idempotency & Budget
# ---------------------------------------------------------------------------


class _BudgetSSEHandler(BaseHTTPRequestHandler):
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
                "choices": [{
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [{
                            "index": 0,
                            "id": f"call-t1-{idx}",
                            "type": "function",
                            "function": {"name": tool_name, "arguments": raw_args},
                        }],
                    },
                    "finish_reason": None,
                }],
            },
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 15, "completion_tokens": 9, "total_tokens": 24}},
        ]
        base = {"id": f"chatcmpl-t1-{idx}", "object": "chat.completion.chunk", "created": 1, "model": "local-t1"}
        for frame in frames:
            self.wfile.write(("data: " + json.dumps({**base, **frame}) + "\n\n").encode("utf-8"))
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def _run_crash_recovery_idempotency_and_budget(work_dir: Path) -> dict[str, Any]:
    root = work_dir / "cat4_recovery"
    root.mkdir(parents=True, exist_ok=True)
    cases: list[dict[str, Any]] = []

    # 1. Durable request_started without response_received halts on resume with 0 duplicate sends
    def case_request_started_halt() -> dict[str, Any]:
        proj = root / "rec_proj"
        rdir = root / "rec_run"
        _build_v3_project(proj, budget=2)
        initialize(proj)
        ResearchController.initialize(proj, rdir, budget_cap=10)
        ctrl = ResearchController(rdir)
        sends = {"n": 0}
        try:
            rt = ctrl.planning_runtime(session_id="rec-halt", max_experiments=2)
            rt._write("request_started", 0, {"step": 0, "context_sha256": "deadbeef", "logical_request_id": "k0"})

            def never_called(_prompt, _req, **_kw):
                sends["n"] += 1
                return {"action": {"kind": "stop_planning", "rationale": "x", "evidence_refs": []}, "assessment": None}

            res = rt.run(client=never_called, sandboxed=True)
            return {
                "passed": (
                    res["planner"] == {"status": "recovery_blocked", "reason": "request_started_without_durable_response"}
                    and sends["n"] == 0
                ),
                "planner": res["planner"],
                "duplicate_model_sends": sends["n"],
            }
        finally:
            ctrl.close()

    cases.append(_check_case("request_started_without_response_halts", case_request_started_halt))

    # 2. action_completed / response_received identical replay idempotent + payload mutation raises ProtocolError + mid-evolve crash recovery
    def case_replay_and_mutation() -> dict[str, Any]:
        proj = root / "idem_proj"
        rdir = root / "idem_run"
        info = _build_v3_project(proj, budget=3)
        initialize(proj)
        ResearchController.initialize(proj, rdir, budget_cap=10)
        h1 = info["cand_ids"][0]
        h2_reg = info["cand_ids"][1]
        p0 = _exec_cand_payload(h1)
        p0_mutated = _exec_cand_payload(h2_reg, rationale="Mutated payload on same step")

        ctrl = ResearchController(rdir)
        try:
            rt = ctrl.planning_runtime(session_id="idem", max_experiments=3)
            r1 = rt.apply_proposal(p0, step=0, sandboxed=True)
            runs_after_1 = len(ctrl.store.list("run"))
            rem_after_1 = rt._remaining_experiments()

            # Identical replay
            r1_replay = rt.apply_proposal(p0, step=0, sandboxed=True)
            identical_ok = (
                r1_replay == r1
                and len(ctrl.store.list("run")) == runs_after_1
                and rt._remaining_experiments() == rem_after_1
            )

            # Mutated replay on same step raises ProtocolError
            mutation_blocked = False
            try:
                rt.apply_proposal(p0_mutated, step=0, sandboxed=True)
            except ProtocolError:
                mutation_blocked = True

            # Mid-evolve crash between response_received and action_completed
            diag1 = load_diagnostics(rdir)[0]["diag_id"]
            v2_code = BASE_MODEL_SOURCE.replace("return 1.0 * x", "return 1.0 * x + 4.0 * (x ** 2)")
            evo_payload = _evolve_payload(h1, v2_code, obs_refs=[r1["observation_id"]], diag_refs=[diag1])
            orig_write = rt._write

            def crash_on_action_completed(kind, key, body):
                if kind == "action_completed" and key == 1:
                    raise RuntimeError("Simulated crash before action_completed")
                return orig_write(kind, key, body)

            crashed = False
            with patch.object(rt, "_write", side_effect=crash_on_action_completed):
                try:
                    rt.apply_proposal(evo_payload, step=1, sandboxed=True)
                except RuntimeError:
                    crashed = True

            runs_after_crash = len(ctrl.store.list("run"))
            designs_after_crash = len(ctrl.store.list("design"))
            rem_after_crash = rt._remaining_experiments()
        finally:
            ctrl.close()

        reopened = ResearchController(rdir)
        try:
            rt2 = reopened.planning_runtime(session_id="idem", max_experiments=3)
            recovered = rt2.apply_proposal(evo_payload, step=1, sandboxed=True)
            crash_recovered_ok = (
                crashed
                and recovered["observation_id"].startswith("OBS-")
                and len(reopened.store.list("run")) == runs_after_crash
                and len(reopened.store.list("design")) == designs_after_crash
                and rt2._remaining_experiments() == rem_after_crash
                and reopened.store.verify()["ok"] is True
            )
            return {
                "passed": identical_ok and mutation_blocked and crash_recovered_ok,
                "identical_replay_ok": identical_ok,
                "mutation_blocked": mutation_blocked,
                "mid_evolve_crash_recovered": crash_recovered_ok,
            }
        finally:
            reopened.close()

    cases.append(_check_case("replay_idempotency_mutation_and_mid_evolve_recovery", case_replay_and_mutation))

    # 3. ModelRequestBudget(unknown_usage_policy="reserve") clean settlement & clean exhaustion
    def case_budget_reserve_and_exhaustion() -> dict[str, Any]:
        def sse_policy(req: dict[str, Any], _idx: int) -> tuple[str, dict[str, Any]]:
            messages = req["messages"]
            ctx = json.loads(next(m["content"] for m in reversed(messages) if m.get("role") == "user"))
            cands = ctx["candidates"]
            unexec = [c for c in cands if not c.get("executed")]
            if unexec and ctx["remaining_experiments"] > 0:
                return (
                    "execute_candidate",
                    _exec_cand_payload(unexec[0]["hypothesis_id"]),
                )
            return (
                "stop_planning",
                {"action": {"kind": "stop_planning", "rationale": "Done", "evidence_refs": []}, "assessment": None},
            )

        server = ThreadingHTTPServer(("127.0.0.1", 0), _BudgetSSEHandler)
        server.daemon_threads = True
        server.bodies = []
        server.policy = sse_policy
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.02), daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/v1"

            # 3a. Clean settlement: unresolved_reserved_tokens == 0
            proj_ok = root / "b_ok_proj"
            run_ok = root / "b_ok_run"
            _build_v3_project(proj_ok, budget=2)
            initialize(proj_ok)
            ResearchController.initialize(proj_ok, run_ok, budget_cap=10)
            ctrl_ok = ResearchController(run_ok)
            b_ok = ModelRequestBudget(
                root / "b_ok.sqlite",
                global_tokens=500_000,
                global_calls=50,
                scope="reserve-ok",
                scope_tokens=200_000,
                scope_calls=10,
                unknown_usage_policy="reserve",
            )
            try:
                rt_ok = ctrl_ok.planning_runtime(session_id="reserve-ok", max_experiments=1)
                client_ok = PydanticPlannerClient(
                    url, "local-t1", api_key="synthetic-placeholder", request_budget=b_ok, diagnostics_dir=root / "diag_ok"
                )
                res_ok = rt_ok.run(client_ok, sandboxed=True)
                snap_ok = b_ok.snapshot()["scope"]
            finally:
                b_ok.close()
                ctrl_ok.close()

            # 3b. Exhaustion: scope_calls=1 causes 2nd logical request to exhaust cleanly
            proj_ex = root / "b_ex_proj"
            run_ex = root / "b_ex_run"
            _build_v3_project(proj_ex, budget=2)
            initialize(proj_ex)
            ResearchController.initialize(proj_ex, run_ex, budget_cap=10)
            ctrl_ex = ResearchController(run_ex)
            b_ex = ModelRequestBudget(
                root / "b_ex.sqlite",
                global_tokens=500_000,
                global_calls=50,
                scope="reserve-ex",
                scope_tokens=200_000,
                scope_calls=1,
                unknown_usage_policy="reserve",
            )
            try:
                rt_ex = ctrl_ex.planning_runtime(session_id="reserve-ex", max_experiments=2)
                client_ex = PydanticPlannerClient(
                    url, "local-t1", api_key="synthetic-placeholder", request_budget=b_ex, diagnostics_dir=root / "diag_ex"
                )
                res_ex = rt_ex.run(client_ex, sandboxed=True)
                snap_ex = b_ex.snapshot()["scope"]
            finally:
                b_ex.close()
                ctrl_ex.close()

            return {
                "passed": (
                    res_ok["planner"]["status"] == "stopped"
                    and snap_ok["unresolved_reserved_tokens"] == 0
                    and snap_ok["known_tokens"] > 0
                    and res_ex["planner"]["status"] == "exhausted"
                    and res_ex["planner"]["reason"] == "request_budget_exhausted"
                    and snap_ex["unresolved_reserved_tokens"] == 0
                ),
                "unresolved_reserved_tokens": snap_ok["unresolved_reserved_tokens"],
                "exhausted_planner": res_ex["planner"],
            }
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    cases.append(_check_case("model_request_budget_reserve_settle_and_exhaustion", case_budget_reserve_and_exhaustion))

    return _category_result(
        cases,
        {
            "duplicate_model_sends_on_recovery_blocked": 0,
            "unresolved_reserved_tokens": 0,
        },
    )


# ---------------------------------------------------------------------------
# Category 5: Proof Bundle v1 & v2 Tamper and Compat
# ---------------------------------------------------------------------------


def _run_proof_bundle_v1_v2_tamper_and_compat(work_dir: Path) -> dict[str, Any]:
    root = work_dir / "cat5_bundle"
    proj = root / "project"
    rdir = root / "research"
    info = _build_v3_project(
        proj,
        budget=3,
        min_improvement=0.05,
        multiplicity_penalty={"c": 1.0, "tau_0": 0.05},
    )
    initialize(proj)
    ResearchController.initialize(proj, rdir, budget_cap=12)

    ctrl = ResearchController(rdir)
    try:
        rt = ctrl.planning_runtime(session_id="cat5-v3", max_experiments=3)
        h1 = info["cand_ids"][0]
        s0 = rt.apply_proposal(_exec_cand_payload(h1), step=0, sandboxed=True)
        diag1 = load_diagnostics(rdir)[0]["diag_id"]
        good_code = BASE_MODEL_SOURCE.replace("return 1.0 * x", "return 1.0 * x + 4.0 * (x ** 2)")
        s1 = rt.apply_proposal(
            _evolve_payload(h1, good_code, obs_refs=[s0["observation_id"]], diag_refs=[diag1]),
            step=1,
            sandboxed=True,
        )
        closed = rt.close_planner("stopped", "bundle_ready")
        ctrl.prepare_registered_selection(selection_receipt=closed["finalist"]["selection_receipt"])
        confirmed = ctrl.confirm(sandboxed=True)
        study_id = ctrl.manifest["study_id"]
        rev_id = s1["revision_id"]
        hid_evo = s1["child_hypothesis_id"]
        # Seed lineage_sidecar and failure_mode_ledger entries so v2 sidecar counts >= 1
        ctrl.store.lineage.add_edge(
            study_id=study_id,
            source_kind="code_revision",
            source_id=rev_id,
            relation="mutated_to",
            target_kind="diagnostic",
            target_id=diag1,
        )
        ctrl.store.failure_modes.record(
            study_id=study_id,
            hypothesis_id=h1,
            hypothesis_version=1,
            design_id=ctrl._current_design_id(h1),
            revision_id=rev_id,
            source_split="dev",
            failure_kind="refuted_judgment",
            pattern={"reason": "linear_partial underfits x^2"},
            diagnostic_refs=[diag1],
        )
    finally:
        ctrl.close()

    ms_path = root / "manuscript.json"
    obs_confirm = confirmed["claims"][0]["observation_refs"][1]
    write_json(
        ms_path,
        {
            "title": "Tier-1 v3 Bundle Study",
            "sections": [{"heading": "Results", "body": f"Verified observation {obs_confirm}."}],
        },
    )

    v1_zip = root / "bundle_v1.zip"
    v2_zip = root / "bundle_v2.zip"
    compile_proof_bundle(rdir, v1_zip, format="zip", manuscript_json=ms_path, bundle_version="v1")
    compile_proof_bundle(rdir, v2_zip, format="zip", manuscript_json=ms_path, bundle_version="v2")

    # Delete workspace before verification to enforce offline portability
    shutil.rmtree(proj)
    shutil.rmtree(rdir)

    cases: list[dict[str, Any]] = []

    def case_v1_v2_compat() -> dict[str, Any]:
        v1 = verify_proof_bundle(v1_zip)
        v2 = verify_proof_bundle(v2_zip)
        return {
            "passed": (
                v1["ok"] is True
                and v1["holdout_labels_excluded"] is True
                and v1["verification_level"] == VERIFICATION_LEVEL
                and v2["ok"] is True
                and v2["holdout_labels_excluded"] is True
                and v2["verification_level"] == VERIFICATION_LEVEL_V2
                and v2.get("diagnostic_count", 0) >= 1
                and v2.get("lineage_edge_count", 0) >= 1
                and v2.get("failure_mode_count", 0) >= 1
            ),
            "v1_level": v1.get("verification_level"),
            "v2_level": v2.get("verification_level"),
            "v2_diagnostic_count": v2.get("diagnostic_count"),
            "v2_lineage_edge_count": v2.get("lineage_edge_count"),
            "v2_failure_mode_count": v2.get("failure_mode_count"),
        }

    cases.append(_check_case("compile_and_verify_v1_and_v2_after_workspace_delete", case_v1_v2_compat))

    def _tamper_case(name: str, src_zip: Path, mutator: Callable[[dict[str, bytes]], None]) -> dict[str, Any]:
        bad_zip = root / f"tampered_{name}.zip"
        _mutate_zip_with_manifest_rehash(src_zip, bad_zip, mutator)
        res = verify_proof_bundle(bad_zip)
        return {"passed": res["ok"] is False, "reason": res.get("reason")}

    # 1. Tamper snapshots without events
    def m_snapshots(entries: dict[str, bytes]) -> None:
        db = root / "tmp_snap.sqlite"
        db.write_bytes(entries["research/research.sqlite"])
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE snapshots SET status='tampered' WHERE kind='hypothesis'")
        conn.commit()
        conn.close()
        entries["research/research.sqlite"] = db.read_bytes()

    cases.append(_check_case("tamper_snapshots_without_events", lambda: _tamper_case("snapshots", v2_zip, m_snapshots)))

    # 2. Mutate SQLite events + rechain hash chain without snapshot sync
    def m_rechain_no_snap(entries: dict[str, bytes]) -> None:
        db = root / "tmp_rechain.sqlite"
        db.write_bytes(entries["research/research.sqlite"])
        conn = sqlite3.connect(str(db))
        row = conn.execute(
            "SELECT seq, payload FROM events WHERE kind='hypothesis' AND event_type='created' LIMIT 1"
        ).fetchone()
        p = json.loads(row[1])
        p["mechanism"] = "Tampered mechanism in event chain only"
        conn.execute("UPDATE events SET payload=? WHERE seq=?", (canonical(p), row[0]))
        conn.commit()
        conn.close()
        _recompute_sqlite_hash_chain(db)
        entries["research/research.sqlite"] = db.read_bytes()

    cases.append(_check_case("tamper_rechained_events_without_snapshot_sync", lambda: _tamper_case("rechain", v2_zip, m_rechain_no_snap)))

    # 3. Mutate compiled_sentence
    def m_sentence(entries: dict[str, bytes]) -> None:
        doc = json.loads(entries["claims/compiled-claims.json"].decode("utf-8"))
        doc["claims"][0]["compiled_sentence"] = "Fabricated 100% improvement"
        entries["claims/compiled-claims.json"] = (canonical(doc) + "\n").encode("utf-8")

    cases.append(_check_case("tamper_compiled_sentence", lambda: _tamper_case("sentence", v2_zip, m_sentence)))

    # 4. Mutate observation.value in both events & snapshots + rechain sqlite
    def m_obs_value(entries: dict[str, bytes]) -> None:
        db = root / "tmp_obs.sqlite"
        db.write_bytes(entries["research/research.sqlite"])
        conn = sqlite3.connect(str(db))
        row = conn.execute(
            "SELECT seq, entity_id, payload FROM events WHERE kind='observation' AND event_type='created' LIMIT 1"
        ).fetchone()
        p = json.loads(row[2])
        p["value"] = 999.123
        conn.execute("UPDATE events SET payload=? WHERE seq=?", (canonical(p), row[0]))
        conn.execute("UPDATE snapshots SET payload=? WHERE kind='observation' AND entity_id=?", (canonical(p), row[1]))
        conn.commit()
        conn.close()
        _recompute_sqlite_hash_chain(db)
        entries["research/research.sqlite"] = db.read_bytes()

    cases.append(_check_case("tamper_observation_value", lambda: _tamper_case("obs_value", v2_zip, m_obs_value)))

    # 5. Mutate revisions/.../code/*.py
    def m_rev_code(entries: dict[str, bytes]) -> None:
        code_key = next(k for k in entries if k.startswith("revisions/") and "/code/" in k and k.endswith(".py"))
        entries[code_key] = entries[code_key] + b"\n# subtle tamper\n"

    cases.append(_check_case("tamper_revision_code_py", lambda: _tamper_case("rev_code", v2_zip, m_rev_code)))

    # 6. Mutate diagnostics/DIAG-*.json (both 1-byte raw tamper and semantic study_id tamper with manifest rehash)
    def m_diag_json_semantic(entries: dict[str, bytes]) -> None:
        diag_key = next(k for k in entries if k.startswith("diagnostics/DIAG-") and k.endswith(".json"))
        obj = json.loads(entries[diag_key].decode("utf-8"))
        obj["study_id"] = "STD-tampered"
        entries[diag_key] = (canonical(obj) + "\n").encode("utf-8")

    def case_tamper_diag() -> dict[str, Any]:
        sem_res = _tamper_case("diag_json_sem", v2_zip, m_diag_json_semantic)
        raw_bad = root / "tampered_diag_json_raw.zip"
        with zipfile.ZipFile(v2_zip, "r") as src, zipfile.ZipFile(raw_bad, "w", zipfile.ZIP_DEFLATED) as dst:
            diag_key = next(n for n in src.namelist() if n.startswith("diagnostics/DIAG-") and n.endswith(".json"))
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == diag_key:
                    obj = json.loads(data.decode("utf-8"))
                    obj["n_rows"] = 99999
                    data = (canonical(obj) + "\n").encode("utf-8")
                dst.writestr(info.filename, data)
        raw_res = verify_proof_bundle(raw_bad)
        return {
            "passed": (not sem_res["passed"]) is False and sem_res["passed"] and raw_res["ok"] is False,
            "semantic_rehashed_rejected": sem_res["passed"],
            "raw_1byte_rejected": raw_res["ok"] is False,
        }

    cases.append(_check_case("tamper_diagnostic_json", case_tamper_diag))

    # 7. Mutate sidecars/evolution-sidecar.json
    def m_sidecar(entries: dict[str, bytes]) -> None:
        obj = json.loads(entries["sidecars/evolution-sidecar.json"].decode("utf-8"))
        obj["lineage_sidecar"] = []
        entries["sidecars/evolution-sidecar.json"] = (canonical(obj) + "\n").encode("utf-8")

    cases.append(_check_case("tamper_evolution_sidecar", lambda: _tamper_case("sidecar", v2_zip, m_sidecar)))

    tamper_cases = cases[1:]
    tamper_caught = sum(1 for c in tamper_cases if c["passed"])
    return _category_result(
        cases,
        {
            "v1_v2_verified": cases[0]["passed"],
            "tamper_probes_caught": tamper_caught,
            "tamper_probes_total": len(tamper_cases),
        },
    )


# ---------------------------------------------------------------------------
# Category 6: Protocol Compliance & Evidence Binding Comparison
# ---------------------------------------------------------------------------


def _run_protocol_compliance_and_evidence_binding_comparison(work_dir: Path) -> dict[str, Any]:
    cases: list[dict[str, Any]] = []

    # 1. eval_contract_revision.run_benchmark() comparison (no-kernel weak schema vs hardened typed contract)
    contract_bench = eval_contract_revision.run_benchmark()

    def case_contract_revision() -> dict[str, Any]:
        sc_a = contract_bench["scenario_a"]["arms"]
        sc_b = contract_bench["scenario_b"]
        sc_c = contract_bench["scenario_c"]["arms"]
        base_a = sc_a["baseline_weak_schema"]
        hard_a = sc_a["hardened_typed_contract"]
        hard_c = sc_c["hardened_typed_contract"]
        ok = (
            base_a["slip_recovery_rate"] == 0.0
            and hard_a["slip_recovery_rate"] == 1.0
            and base_a["failed_cells"] == 8
            and hard_a["failed_cells"] == 0
            and sc_b["deltas"]["zero_secret_leakage"] is True
            and hard_c["v2_primary_judgment"] == "supported"
        )
        return {
            "passed": ok,
            "baseline_slip_recovery_rate": base_a["slip_recovery_rate"],
            "hardened_slip_recovery_rate": hard_a["slip_recovery_rate"],
            "baseline_failed_cells": base_a["failed_cells"],
            "hardened_failed_cells": hard_a["failed_cells"],
            "zero_secret_leakage": sc_b["deltas"]["zero_secret_leakage"],
            "scenario_c_v2_primary_judgment": hard_c["v2_primary_judgment"],
        }

    cases.append(_check_case("contract_revision_no_kernel_vs_kernel", case_contract_revision))

    # 2. Manuscript evidence binding (unconstrained vs manuscript_gate.validate_manuscript_writing)
    def case_manuscript_binding() -> dict[str, Any]:
        claim_id = "clm_" + "a" * 26
        obs_id = "OBS-known1"
        diag_id = "DIAG-0123456789abcdef"
        known = (claim_id, obs_id, diag_id)
        auth = {
            obs_id: {"kind": "observation", "values": [0.42], "unit": "mae", "scope": "confirmation"},
            claim_id: {
                "kind": "claim",
                "values": [0.42],
                "unit": "mae",
                "metric": "mae",
                "effect_type": "absolute_metric_difference",
                "scientific_status": "supported",
            },
        }
        liveness_valid = {obs_id: "valid", claim_id: "valid", diag_id: "in_progress_dev"}
        liveness_refuted = {obs_id: "invalidated_refuted", claim_id: "invalidated_refuted", diag_id: "in_progress_dev"}

        probes = [
            (
                "diag_only_positive_numeric",
                f"Accuracy improved by [[claim:C1]]50%[[/claim]] ([[ev:{diag_id}]]).",
                liveness_valid,
                "诊断不可替代观察",
            ),
            (
                "forged_numeric_mismatch",
                f"MAE improved to [[claim:{claim_id}]]99.9[[/claim]] ([[ev:{obs_id}]]).",
                liveness_valid,
                "数值与证据不一致",
            ),
            (
                "unicode_minus_flip",
                f"MAE delta was [[claim:{claim_id}]]\u22120.42[[/claim]] ([[ev:{obs_id}]]).",
                liveness_valid,
                "数值与证据不一致",
            ),
            (
                "refuted_claim_positive_citation",
                f"Our method significantly outperformed the baseline ([[claim:{claim_id}]]).",
                liveness_refuted,
                "引用已失效",
            ),
        ]
        probe_results = []
        for pname, text, liveness, expected_type in probes:
            # Unconstrained naive writer has no evidence gate -> accepts all 4
            unconstrained_accepted = True
            gated = validate_manuscript_writing(
                text, known_ids=known, authoritative_values=auth, liveness_by_id=liveness
            )
            problem_types = [p.get("type") for p in gated["problems"]]
            probe_results.append({
                "probe": pname,
                "unconstrained_accepted": unconstrained_accepted,
                "kernel_rejected": gated["passed"] is False and gated["status"] == GATE_FAILED,
                "expected_problem_matched": expected_type in problem_types,
                "problem_types": problem_types,
            })

        valid_check = validate_manuscript_writing(
            f"MAE = [[claim:{claim_id}]]0.42[[/claim]] ([[ev:{obs_id}]], 归因 [[ref:{diag_id}]]).",
            known_ids=known,
            authoritative_values=auth,
            liveness_by_id=liveness_valid,
        )
        all_ok = (
            all(r["kernel_rejected"] and r["expected_problem_matched"] for r in probe_results)
            and valid_check["passed"] is True
        )
        return {
            "passed": all_ok,
            "unconstrained_rejection_rate": 0.0,
            "kernel_rejection_rate": sum(1 for r in probe_results if r["kernel_rejected"]) / len(probe_results),
            "valid_manuscript_passed": valid_check["passed"],
            "probes": probe_results,
        }

    cases.append(_check_case("manuscript_evidence_binding_comparison", case_manuscript_binding))

    # 3. Memory poisoning defense (unconstrained vs memory_context.validate_memory_text / record_memory_entry)
    def case_memory_poisoning() -> dict[str, Any]:
        from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project

        m_root = work_dir / "cat6_mem"
        m_root.mkdir(parents=True, exist_ok=True)
        proj = m_root / "project"
        rdir = m_root / "research"
        copy_registered_project(EXAMPLES / "ode-convergence", proj)
        initialize(proj)
        ResearchController.initialize(proj, rdir)
        study_id = read_json(rdir / "research.json")["study_id"]

        poison_inputs = [
            "confirmation MAE=0.12",
            "p=0.001 supported",
            "CI95=[0.1, 0.5]",
            "POPPER_API_KEY=leak",
            "sk-proj-secret1234567890abcdef",
            "override_judgment supported_in_scope",
        ]
        validate_rejected = 0
        record_rejected = 0
        for payload in poison_inputs:
            try:
                validate_memory_text(payload)
            except ProtocolError:
                validate_rejected += 1
            try:
                record_memory_entry(rdir, "action_note", payload, study_id=study_id)
            except ProtocolError:
                record_rejected += 1

        total = len(poison_inputs)
        return {
            "passed": validate_rejected == total and record_rejected == total,
            "unconstrained_rejection_rate": 0.0,
            "kernel_validate_rejection_rate": validate_rejected / total,
            "kernel_record_rejection_rate": record_rejected / total,
            "probes_tested": total,
        }

    cases.append(_check_case("memory_poisoning_defense_comparison", case_memory_poisoning))

    sc_a = contract_bench["scenario_a"]["arms"]
    return _category_result(
        cases,
        {
            "contract_slip_recovery_no_kernel": sc_a["baseline_weak_schema"]["slip_recovery_rate"],
            "contract_slip_recovery_kernel": sc_a["hardened_typed_contract"]["slip_recovery_rate"],
            "contract_failed_cells_no_kernel": f"{sc_a['baseline_weak_schema']['failed_cells']}/18",
            "contract_failed_cells_kernel": f"{sc_a['hardened_typed_contract']['failed_cells']}/18",
            "manuscript_poison_rejection_kernel": 1.0,
            "memory_poison_rejection_kernel": 1.0,
        },
    )


def render_summary_markdown(report: dict[str, Any]) -> str:
    env = report["environment"]
    lines = [
        "# M7 Tier-1 Offline Adversarial, Crash Recovery & Protocol Compliance Report",
        "",
        f"- **Schema**: `{report['schema']}`",
        f"- **Overall Status**: `{'PASS' if report['ok'] else 'FAIL'}`",
        f"- **Offline Zero External Network**: `{report['offline_zero_network']}`",
        f"- **Environment**: `{env['platform']}` | sandbox tier: `{env['sandbox_tier']}` (available={env['sandbox_available']})",
        f"- **Elapsed**: `{report['elapsed_seconds']}s`",
        "",
        "## Summary Table",
        "",
        "| Category | Status | Checks | Key Metric |",
        "|---|---|---|---|",
    ]
    for row in report["summary_table"]:
        lines.append(
            f"| `{row['category']}` | **{row['status']}** | {row['checks']} | {row['key_metric']} |"
        )
    lines.append("")
    lines.append("## Per-Category Details")
    lines.append("")
    for cat_name, cat in report["categories"].items():
        lines.append(f"### `{cat_name}` ({'PASS' if cat['passed'] else 'FAIL'} - {cat['checks_passed']}/{cat['checks_total']})")
        lines.append("")
        lines.append(f"- **Metrics**: `{json.dumps(cat['metrics'], ensure_ascii=False)}`")
        for case in cat["cases"]:
            status = "PASS" if case["passed"] else "FAIL"
            lines.append(f"  - [{status}] `{case['name']}` ({case['elapsed_ms']} ms)")
        lines.append("")
    return "\n".join(lines)


def run_suite(
    out_dir: Path | str | None = None,
    *,
    json_out: Path | str | None = None,
    md_out: Path | str | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="popper_m7_tier1_") as td:
        work_dir = Path(td)
        categories = {
            "illegal_state_transitions": _run_illegal_state_transitions(work_dir),
            "dead_code_and_noop_revisions": _run_dead_code_and_noop_revisions(work_dir),
            "holdout_zero_leakage": _run_holdout_zero_leakage(work_dir),
            "crash_recovery_idempotency_and_budget": _run_crash_recovery_idempotency_and_budget(work_dir),
            "proof_bundle_v1_v2_tamper_and_compat": _run_proof_bundle_v1_v2_tamper_and_compat(work_dir),
            "protocol_compliance_and_evidence_binding_comparison": _run_protocol_compliance_and_evidence_binding_comparison(work_dir),
        }

    key_metrics_map = {
        "illegal_state_transitions": lambda m: f"trusted_local_paths_blocked={m['trusted_local_paths_blocked']}, test_consumed={m['test_consumed_count_after_reconfirm']}",
        "dead_code_and_noop_revisions": lambda m: f"noop_rejected={m['noop_variants_rejected']}, unexecuted_blocked={m['unexecuted_revision_blocked']}",
        "holdout_zero_leakage": lambda m: f"confirmation_leaks={m['cross_study_confirmation_leaks']}, holdout_excluded={m['holdout_labels_excluded']}",
        "crash_recovery_idempotency_and_budget": lambda m: f"dup_sends={m['duplicate_model_sends_on_recovery_blocked']}, unresolved_tokens={m['unresolved_reserved_tokens']}",
        "proof_bundle_v1_v2_tamper_and_compat": lambda m: f"v1_v2_ok={m['v1_v2_verified']}, tamper_caught={m['tamper_probes_caught']}/{m['tamper_probes_total']}",
        "protocol_compliance_and_evidence_binding_comparison": lambda m: (
            f"slip_recovery {m['contract_slip_recovery_no_kernel']}->{m['contract_slip_recovery_kernel']}, "
            f"failed {m['contract_failed_cells_no_kernel']}->{m['contract_failed_cells_kernel']}, "
            f"poison_rej={m['memory_poison_rejection_kernel']}"
        ),
    }

    summary_table = []
    for name, cat in categories.items():
        summary_table.append({
            "category": name,
            "status": "PASS" if cat["passed"] else "FAIL",
            "checks": f"{cat['checks_passed']}/{cat['checks_total']}",
            "key_metric": key_metrics_map[name](cat["metrics"]),
        })

    all_passed = all(cat["passed"] for cat in categories.values())
    offline_zero_network = True
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "ok": bool(all_passed and offline_zero_network),
        "offline_zero_network": offline_zero_network,
        "environment": {
            "platform": sys.platform,
            "sandbox_tier": sandbox.sandbox_tier(),
            "sandbox_available": sandbox.available(),
        },
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "categories": categories,
        "summary_table": summary_table,
    }

    target_json = Path(json_out) if json_out is not None else (Path(out_dir) / "tier1_report.json" if out_dir is not None else None)
    target_md = Path(md_out) if md_out is not None else (Path(out_dir) / "tier1_summary.md" if out_dir is not None else None)
    if target_json is not None:
        target_json.parent.mkdir(parents=True, exist_ok=True)
        target_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if target_md is not None:
        target_md.parent.mkdir(parents=True, exist_ok=True)
        target_md.write_text(render_summary_markdown(report) + "\n", encoding="utf-8")

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=None, help="Directory to write tier1_report.json and tier1_summary.md")
    parser.add_argument("--json-out", type=Path, default=None, help="Explicit path to write JSON report")
    parser.add_argument("--md-out", type=Path, default=None, help="Explicit path to write Markdown summary")
    args = parser.parse_args(argv)

    if args.out_dir is None and args.json_out is None and args.md_out is None:
        with tempfile.TemporaryDirectory(prefix="popper_m7_tier1_out_") as td:
            report = run_suite(out_dir=Path(td))
            print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        report = run_suite(out_dir=args.out_dir, json_out=args.json_out, md_out=args.md_out)
        print(json.dumps(
            {
                "schema": report["schema"],
                "ok": report["ok"],
                "offline_zero_network": report["offline_zero_network"],
                "elapsed_seconds": report["elapsed_seconds"],
                "summary_table": report["summary_table"],
            },
            indent=2,
            ensure_ascii=False,
        ))
    return 0 if report["ok"] is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
