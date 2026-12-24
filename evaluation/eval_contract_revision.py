"""Offline deterministic wire-driven benchmark for contract hardening & scope-aware revision.

Zero live external network calls. Exercises real HTTP SSE streaming on localhost
(127.0.0.1), real PydanticPlannerClient / _BaselineWeakSchemaClient, real
ResearchRuntime / _BaselineWeakRuntime, real ResearchController, and real
ResearchStore SQLite persistence across three scenarios:
  - Scenario A: 18-cell deterministic SSE cohort (10 clean + 8 initial stop-slip cells)
  - Scenario B: Double-rejection persistence, failure categorization & secret redaction
  - Scenario C: Scope-aware revision-to-retest trajectory on paired-unit-ci/v2

Usage:
  python evaluation/eval_contract_revision.py [--out <json_path>]
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import random
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from popper.core import ProtocolError, canonical, digest, initialize, write_json
from popper.model_budget import ModelRequestBudget
from popper.research.controller import ResearchController
from popper.research.runtime import ResearchRuntime
from popper.research.unit_comparison import SCHEMA as PAIRED_UNIT_V2_SCHEMA
from popper.transport.pydantic_planner import ProposalEnvelope, PydanticPlannerClient

SECRET_KEY = "TOP_SECRET_API_KEY"
SECRET_VAL = "sk-eval-secret-123"


def _collect_property_names(node: Any) -> set[str]:
    names: set[str] = set()
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            names.update(props.keys())
        for value in node.values():
            names.update(_collect_property_names(value))
    elif isinstance(node, list):
        for item in node:
            names.update(_collect_property_names(item))
    return names


def _stop_schema_forbids_candidate_id(tools: list[dict[str, Any]]) -> bool:
    by_name = {
        t["function"]["name"]: t["function"].get("parameters", {})
        for t in tools
        if isinstance(t, dict) and isinstance(t.get("function"), dict)
    }
    stop_params = by_name.get("stop_planning")
    if not isinstance(stop_params, dict):
        return False
    action_schema = (stop_params.get("properties") or {}).get("action")
    if not isinstance(action_schema, dict):
        return False
    return (
        action_schema.get("additionalProperties") is False
        and "candidate_id" not in _collect_property_names(action_schema)
    )


def _extract_last_user_context(messages: list[dict[str, Any]]) -> dict[str, Any]:
    for msg in reversed(messages):
        if msg.get("role") == "user" and isinstance(msg.get("content"), str):
            return json.loads(msg["content"])
    raise ValueError("No user context message found on wire")


def _extract_last_tool_feedback(messages: list[dict[str, Any]]) -> Any | None:
    for msg in reversed(messages):
        if msg.get("role") == "tool" and isinstance(msg.get("content"), str):
            try:
                parsed, _ = json.JSONDecoder().raw_decode(msg["content"])
                return parsed
            except ValueError:
                return msg["content"]
    return None


def _is_structured_repair_feedback(feedback: Any) -> bool:
    return (
        isinstance(feedback, dict)
        and isinstance(feedback.get("allowed_fields"), list)
        and isinstance(feedback.get("forbidden_fields"), list)
    )


class _BaselineWeakSchemaClient(PydanticPlannerClient):
    """Pre-hardening client: shared loose ProposalEnvelope, no per-tool schema, no structured repair."""

    tool_models = {
        "execute_candidate": ProposalEnvelope,
        "revise_hypothesis": ProposalEnvelope,
        "stop_planning": ProposalEnvelope,
    }
    tool_descriptions = {
        "execute_candidate": "Propose this registered research action.",
        "revise_hypothesis": "Propose this registered research action.",
        "stop_planning": "Propose this registered research action.",
    }
    use_repair_feedback = False

    def instructions(self) -> str:
        return (
            "Call one registered tool with action and optional assessment. "
            "hypothesis_id may be a registered ID or null."
        )

    def decide(
        self,
        context,
        *,
        validate_action,
        on_event=None,
        logical_request_id=None,
        cancel_event=None,
        on_progress=None,
    ):
        def pre_fix_on_event(event: dict[str, Any]) -> None:
            # Pre-fix transport lost attempt-2 field-level rejection details inside UnexpectedModelBehavior.
            if event.get("kind") == "model_response_rejected" and event.get("attempt_index", 1) > 1:
                return
            if on_event is not None:
                on_event(event)

        try:
            return super().decide(
                context,
                validate_action=validate_action,
                on_event=pre_fix_on_event,
                logical_request_id=logical_request_id,
                cancel_event=cancel_event,
                on_progress=on_progress,
            )
        except ProtocolError as err:
            # Pre-fix transport raised an uncategorized ProtocolError on contract exhaustion.
            if getattr(err, "category", None) == "action_contract_rejected":
                legacy_err = ProtocolError(str(err))
                raise legacy_err from None
            raise


class _BaselineWeakRuntime(ResearchRuntime):
    """Pre-hardening runtime: no scope_mapping/action_surface in context, coarse failure category."""

    def context(self):
        ctx = super().context()
        ctx.pop("scope_mapping", None)
        ctx.pop("action_surface", None)
        return ctx

    def close_planner(self, status, reason):
        if status == "failed" and reason == "planner_or_execution_failure":
            reason = "execution_or_contract_failure"
        return super().close_planner(status, reason)


class _WireDrivenSSEHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        request_body = json.loads(self.rfile.read(length))
        self.server.bodies.append(request_body)
        idx = len(self.server.bodies) - 1

        tool_name, payload = self.server.policy(request_body, idx)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            raw_args = canonical(payload)
            mid = len(raw_args) // 2
            base = {
                "id": f"chatcmpl-eval-{idx}",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "local-eval-model",
            }
            frames = [
                {
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "tool_calls": [{
                                "index": 0,
                                "id": f"call-eval-{idx}",
                                "type": "function",
                                "function": {"name": tool_name, "arguments": raw_args[:mid]},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {"arguments": raw_args[mid:]},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                {"choices": [], "usage": {"prompt_tokens": 16, "completion_tokens": 10, "total_tokens": 26}},
            ]
            for frame in frames:
                self.wfile.write(("data: " + json.dumps({**base, **frame}) + "\n\n").encode("utf-8"))
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class _LocalSSEServer:
    def __init__(self, policy):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _WireDrivenSSEHandler)
        self.server.daemon_threads = True
        self.server.bodies = []
        self.server.policy = policy
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.02),
            daemon=True,
        )
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return self.server.bodies

    def reset(self, policy) -> None:
        self.server.bodies = []
        self.server.policy = policy

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def _make_budget(path: Path, scope: str) -> ModelRequestBudget:
    return ModelRequestBudget(
        path,
        global_tokens=5_000_000,
        global_calls=500,
        scope=scope,
        scope_tokens=500_000,
        scope_calls=50,
    )


def _setup_quadratic_controller(work_dir: Path, name: str) -> ResearchController:
    source = ROOT / "examples" / "quadratic"
    project = work_dir / f"{name}_project"
    shutil.copytree(source, project, ignore=shutil.ignore_patterns(".popper", "__pycache__"))
    initialize(project)
    run_dir = work_dir / f"{name}_research"
    ResearchController.initialize(project, run_dir, budget_cap=6)
    return ResearchController(run_dir)


def _build_polynomial_v2_project(project: Path) -> dict[str, Any]:
    """Create a standalone paired-unit-ci/v2 polynomial project (3 candidates, budget 3)."""
    project.mkdir(parents=True, exist_ok=True)
    source = (ROOT / "examples" / "quadratic" / "model.py").read_text(encoding="utf-8")
    anchor = '    Path(args.output).write_text(json.dumps(result, allow_nan=False), encoding="utf-8")'
    audit_snippet = '''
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
    if anchor not in source:
        raise AssertionError("examples/quadratic/model.py anchor changed")
    (project / "model.py").write_text(source.replace(anchor, anchor + audit_snippet), encoding="utf-8")

    groups: dict[str, str] = {}
    rng = random.Random(401027)
    for split, count, domains in [
        ("train", 64, ["fitting"]),
        ("dev", 80, ["diagnostic", "transport"]),
        ("test", 48, ["confirmation"]),
    ]:
        rows = []
        for i in range(count):
            domain = domains[i % len(domains)]
            x = rng.uniform(-2.5, 2.5)
            row = {
                "id": f"{domain}-{split}-{i}",
                "x": x,
                "y": 1.0 + 0.2 * x + 0.4 * x * x + rng.gauss(0.0, 0.04),
            }
            rows.append(row)
            groups[row["id"]] = row["id"]
        write_json(project / f"{split}.json", rows)

    baseline = {"degree": 0}
    candidates = [{"degree": 1}, {"degree": 2}, {"degree": 3}]
    registered = {
        digest(baseline): {
            "config": baseline,
            "hypothesis_id": "H-control-" + digest(baseline)[:12],
            "is_baseline": True,
        }
    }
    predictions: dict[str, Any] = {}
    contrasts: dict[str, Any] = {}
    for i, config in enumerate(candidates):
        hid = "H-" + digest({"index": i, "config": config})[:16]
        alternate = f"H-equivalence-{i}"
        registered[digest(config)] = {"config": config, "hypothesis_id": hid, "is_baseline": False}
        predictions[hid] = {"operator": "gt", "threshold": 0.05}
        predictions[alternate] = {"operator": "between", "threshold": [-0.05, 0.05]}
        contrasts[hid] = {"alternative_id": alternate}

    protocol = {
        "schema": PAIRED_UNIT_V2_SCHEMA,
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
    spec = {
        "name": "polynomial-transfer-eval",
        "objective": "Compare registered polynomial interventions using MSE in primary environment B.",
        "entrypoint": "model.py",
        "code_files": ["model.py"],
        "train": "train.json",
        "dev": "dev.json",
        "test": "test.json",
        "baseline": baseline,
        "candidates": candidates,
        "metric": protocol["metric"],
        "seeds": [23],
        "budget": 3,
        "timeout_seconds": 30,
        "min_improvement": 0.05,
        "provenance_files": ["judgment-protocol.json"],
        "analysis_slices": [
            {"slice_id": "s9", "rule": {"kind": "id_prefix", "value": "transport-"}},
            {"slice_id": "s7", "rule": {"kind": "id_prefix", "value": "diagnostic-"}},
        ],
        "analysis_slice_splits": ["dev"],
    }
    write_json(project / "experiment.json", spec)
    write_json(project / "judgment-protocol.json", protocol)
    return protocol


# ---------------------------------------------------------------------------
# Scenario A: 18-Cell Wire-Driven Deterministic Cohort
# ---------------------------------------------------------------------------

def _scenario_a_policy(slip_on_first_stop: bool):
    def policy(request_body: dict[str, Any], _call_idx: int) -> tuple[str, dict[str, Any]]:
        messages = request_body["messages"]
        ctx = _extract_last_user_context(messages)
        candidates = ctx["candidates"]
        executed = [c for c in candidates if c.get("executed")]
        if not executed:
            target = candidates[0]["hypothesis_id"]
            return (
                "execute_candidate",
                {
                    "action": {
                        "kind": "execute_candidate",
                        "candidate_id": target,
                        "rationale": "Evaluate initial registered candidate.",
                        "evidence_refs": [],
                    },
                    "assessment": None,
                },
            )

        feedback = _extract_last_tool_feedback(messages)
        if feedback is None:
            if slip_on_first_stop:
                return (
                    "stop_planning",
                    {
                        "action": {
                            "kind": "stop_planning",
                            "candidate_id": executed[0]["hypothesis_id"],
                            "rationale": "Stop after evaluating initial candidate.",
                            "evidence_refs": [],
                        },
                        "assessment": None,
                    },
                )
            return (
                "stop_planning",
                {
                    "action": {
                        "kind": "stop_planning",
                        "rationale": "Stop cleanly after evaluating candidate.",
                        "evidence_refs": [],
                    },
                    "assessment": None,
                },
            )

        # Attempt 2: obey structured format_repair_feedback if present on the wire.
        if _is_structured_repair_feedback(feedback):
            forbidden = set(feedback.get("forbidden_fields") or [])
            action = {
                "kind": "stop_planning",
                "rationale": "Stop cleanly following structured repair feedback.",
                "evidence_refs": [],
            }
            for key in list(action):
                if key in forbidden:
                    del action[key]
            return ("stop_planning", {"action": action, "assessment": None})

        # Without structured repair feedback, model lacks field-level allow/forbid map.
        return (
            "stop_planning",
            {
                "action": {
                    "kind": "stop_planning",
                    "candidate_id": executed[0]["hypothesis_id"],
                    "rationale": "Retry stop without field guidance.",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
        )

    return policy


def run_scenario_a(work_dir: Path, sse_server: _LocalSSEServer) -> dict[str, Any]:
    cell_specs = [{"cell_index": i, "slip_on_first_stop": i >= 10} for i in range(18)]
    arms: dict[str, Any] = {}

    for arm_name, client_cls, runtime_cls in [
        ("baseline_weak_schema", _BaselineWeakSchemaClient, _BaselineWeakRuntime),
        ("hardened_typed_contract", PydanticPlannerClient, ResearchRuntime),
    ]:
        episodes: list[dict[str, Any]] = []
        for spec in cell_specs:
            idx = spec["cell_index"]
            slip = spec["slip_on_first_stop"]
            cell_dir = work_dir / "scenario_a" / arm_name / f"cell_{idx:02d}"
            cell_dir.mkdir(parents=True, exist_ok=True)
            sse_server.reset(_scenario_a_policy(slip))
            ctrl = _setup_quadratic_controller(cell_dir, f"quad_{idx:02d}")
            budget = _make_budget(cell_dir / "budget.sqlite", f"scA-{arm_name}-{idx}")
            try:
                runtime = runtime_cls(ctrl, session_id=f"scA-{arm_name}-{idx}", max_experiments=2)
                client = client_cls(
                    sse_server.url,
                    "local-eval-model",
                    api_key="synthetic-placeholder",
                    request_budget=budget,
                    diagnostics_dir=cell_dir / "diagnostics",
                )
                result = runtime.run(client, trusted_local=True)
                rejected_records = runtime.records("model_response_rejected")
                accepted_records = runtime.records("model_output_accepted")

                tool_msgs = [
                    msg["content"]
                    for req in sse_server.bodies
                    for msg in req.get("messages", [])
                    if msg.get("role") == "tool"
                ]
                repair_delivered = False
                for raw in tool_msgs:
                    try:
                        parsed, _ = json.JSONDecoder().raw_decode(raw)
                        if _is_structured_repair_feedback(parsed):
                            repair_delivered = True
                    except ValueError:
                        pass

                stop_forbids_cand = bool(
                    sse_server.bodies
                    and _stop_schema_forbids_candidate_id(sse_server.bodies[0].get("tools", []))
                )
                episodes.append({
                    "cell_index": idx,
                    "slip_injected": slip,
                    "planner_status": result["planner"]["status"],
                    "planner_reason": result["planner"]["reason"],
                    "integrity_ok": bool(result["integrity"]["ok"]),
                    "wire_calls": len(sse_server.bodies),
                    "stop_schema_forbids_candidate_id": stop_forbids_cand,
                    "repair_feedback_delivered": repair_delivered,
                    "rejected_count": len(rejected_records),
                    "accepted_count": len(accepted_records),
                })
            finally:
                budget.close()
                ctrl.close()

        total = len(episodes)
        completed = sum(1 for e in episodes if e["planner_status"] == "stopped")
        failed = sum(1 for e in episodes if e["planner_status"] == "failed")
        slip_episodes = [e for e in episodes if e["slip_injected"]]
        slip_recovered = sum(1 for e in slip_episodes if e["planner_status"] == "stopped")
        arms[arm_name] = {
            "total_cells": total,
            "clean_cells": total - len(slip_episodes),
            "slip_cells": len(slip_episodes),
            "completed_cells": completed,
            "failed_cells": failed,
            "failure_rate": round(failed / total, 6) if total else 0.0,
            "completion_rate": round(completed / total, 6) if total else 0.0,
            "slip_recovery_rate": round(slip_recovered / len(slip_episodes), 6) if slip_episodes else 0.0,
            "schema_forbids_candidate_id_cells": sum(1 for e in episodes if e["stop_schema_forbids_candidate_id"]),
            "repair_feedback_delivered_cells": sum(1 for e in episodes if e["repair_feedback_delivered"]),
            "integrity_ok_cells": sum(1 for e in episodes if e["integrity_ok"]),
            "episodes": episodes,
        }

    base = arms["baseline_weak_schema"]
    hard = arms["hardened_typed_contract"]
    return {
        "description": "18-cell deterministic SSE cohort (10 clean + 8 initial stop-with-candidate_id slip cells)",
        "arms": arms,
        "deltas": {
            "failed_cells_delta": hard["failed_cells"] - base["failed_cells"],
            "failure_rate_delta": round(hard["failure_rate"] - base["failure_rate"], 6),
            "completion_rate_delta": round(hard["completion_rate"] - base["completion_rate"], 6),
            "slip_recovery_rate_delta": round(hard["slip_recovery_rate"] - base["slip_recovery_rate"], 6),
        },
    }


# ---------------------------------------------------------------------------
# Scenario B: Double-Rejection Persistence & Failure Categorization
# ---------------------------------------------------------------------------

def _scenario_b_policy(request_body: dict[str, Any], _call_idx: int) -> tuple[str, dict[str, Any]]:
    return (
        "stop_planning",
        {
            "action": {
                "kind": "stop_planning",
                "candidate_id": "H-forbidden-candidate",
                "revision": {"mechanism": "forbidden"},
                "rationale": "Double bad stop probe",
                "evidence_refs": [],
                SECRET_KEY: SECRET_VAL,
            },
            "assessment": None,
        },
    )


def run_scenario_b(work_dir: Path, sse_server: _LocalSSEServer) -> dict[str, Any]:
    arms: dict[str, Any] = {}
    for arm_name, client_cls, runtime_cls in [
        ("baseline_weak_schema", _BaselineWeakSchemaClient, _BaselineWeakRuntime),
        ("hardened_typed_contract", PydanticPlannerClient, ResearchRuntime),
    ]:
        cell_dir = work_dir / "scenario_b" / arm_name
        cell_dir.mkdir(parents=True, exist_ok=True)
        sse_server.reset(_scenario_b_policy)
        ctrl = _setup_quadratic_controller(cell_dir, "quad_b")
        budget = _make_budget(cell_dir / "budget.sqlite", f"scB-{arm_name}")
        try:
            runtime = runtime_cls(ctrl, session_id=f"scB-{arm_name}", max_experiments=2)
            client = client_cls(
                sse_server.url,
                "local-eval-model",
                api_key="synthetic-placeholder",
                request_budget=budget,
                diagnostics_dir=cell_dir / "diagnostics",
            )
            result = runtime.run(client, trusted_local=True)
            rejected = runtime.records("model_response_rejected")
            received = runtime.records("model_response_received")
            accepted = runtime.records("model_output_accepted")

            tool_msgs = [
                msg["content"]
                for req in sse_server.bodies
                for msg in req.get("messages", [])
                if msg.get("role") == "tool"
            ]
            serialized_audit = json.dumps(
                {
                    "result": result,
                    "rejected": [r["body"] for r in rejected],
                    "received": [
                        {k: v for k, v in r["body"].items() if k != "response"}
                        for r in received
                    ],
                    "tool_msgs": tool_msgs,
                },
                ensure_ascii=False,
            )
            secret_leaked = (SECRET_KEY in serialized_audit) or (SECRET_VAL in serialized_audit)
            attempt_2_details = [
                r["body"].get("details")
                for r in rejected
                if r["body"].get("attempt_index") == 2 and r["body"].get("details")
            ]
            arms[arm_name] = {
                "planner_status": result["planner"]["status"],
                "failure_category": result["planner"]["reason"],
                "persisted_received_count": len(received),
                "persisted_rejection_count": len(rejected),
                "persisted_accepted_count": len(accepted),
                "attempt_indices_persisted": [r["body"].get("attempt_index") for r in rejected],
                "attempt_2_field_details_preserved": bool(attempt_2_details),
                "attempt_2_details": attempt_2_details[0] if attempt_2_details else None,
                "secret_leaked": secret_leaked,
                "integrity_ok": bool(result["integrity"]["ok"]),
            }
        finally:
            budget.close()
            ctrl.close()

    base = arms["baseline_weak_schema"]
    hard = arms["hardened_typed_contract"]
    return {
        "description": "Double-rejection SSE persistence, failure categorization & secret redaction",
        "arms": arms,
        "deltas": {
            "persisted_rejection_count_delta": hard["persisted_rejection_count"] - base["persisted_rejection_count"],
            "attempt_2_field_details_restored": (
                not base["attempt_2_field_details_preserved"]
                and hard["attempt_2_field_details_preserved"]
            ),
            "failure_category_transition": f"{base['failure_category']} -> {hard['failure_category']}",
            "zero_secret_leakage": (not base["secret_leaked"]) and (not hard["secret_leaked"]),
        },
    }


# ---------------------------------------------------------------------------
# Scenario C: Scope-Aware Revision-to-Retest Trajectory (paired-unit-ci/v2)
# ---------------------------------------------------------------------------

def _scenario_c_policy(request_body: dict[str, Any], _call_idx: int) -> tuple[str, dict[str, Any]]:
    ctx = _extract_last_user_context(request_body["messages"])
    candidates = ctx["candidates"]
    h1, h2 = candidates[0], candidates[1]

    if not h1["executed"]:
        return (
            "execute_candidate",
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1["hypothesis_id"],
                    "rationale": "Evaluate initial linear candidate H1 before considering revision.",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
        )

    if not h2["executed"]:
        scope_mapping = ctx.get("scope_mapping")
        action_surface = ctx.get("action_surface")
        rev_surface = (action_surface or {}).get("revise_hypothesis") or {}
        if (
            isinstance(scope_mapping, dict)
            and isinstance(action_surface, dict)
            and h2["version"] == 1
            and rev_surface.get("allowed") is True
            and h2["hypothesis_id"] in (rev_surface.get("eligible_hypothesis_ids") or [])
            and (rev_surface.get("available_evidence_refs") or [])
        ):
            primary_scope = scope_mapping["primary_dev_scope_id"]
            obs_ref = rev_surface["available_evidence_refs"][0]
            return (
                "revise_hypothesis",
                {
                    "action": {
                        "kind": "revise_hypothesis",
                        "hypothesis_id": h2["hypothesis_id"],
                        "mechanism": f"Quadratic term captures curvature in primary scope {primary_scope}.",
                        "applicability": primary_scope,
                        "predictions": [f"Quadratic candidate improves MSE over baseline in {primary_scope}."],
                        "rationale": f"Revise H2 targeting {primary_scope} using prior dev observation {obs_ref}.",
                        "evidence_refs": [obs_ref],
                    },
                    "assessment": None,
                },
            )

        # Either baseline (no scope_mapping/action_surface) or H2 already revised to v2 -> execute H2.
        obs_refs = [
            ref
            for ev in (ctx.get("raw_evidence") or [])
            if ev.get("hypothesis_id") == h1["hypothesis_id"] and ev.get("scope") == ctx.get("primary_scope_id")
            for ref in (ev.get("evidence_refs") or [])
        ]
        return (
            "execute_candidate",
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h2["hypothesis_id"],
                    "rationale": "Execute candidate H2.",
                    "evidence_refs": obs_refs[:1],
                },
                "assessment": None,
            },
        )

    return (
        "stop_planning",
        {
            "action": {
                "kind": "stop_planning",
                "rationale": "Primary scope evaluation completed for evaluated candidates.",
                "evidence_refs": [],
            },
            "assessment": None,
        },
    )


def run_scenario_c(work_dir: Path, sse_server: _LocalSSEServer) -> dict[str, Any]:
    arms: dict[str, Any] = {}
    for arm_name, client_cls, runtime_cls in [
        ("baseline_weak_schema", _BaselineWeakSchemaClient, _BaselineWeakRuntime),
        ("hardened_typed_contract", PydanticPlannerClient, ResearchRuntime),
    ]:
        cell_dir = work_dir / "scenario_c" / arm_name
        project = cell_dir / "poly_project"
        run_dir = cell_dir / "poly_research"
        _build_polynomial_v2_project(project)
        initialize(project)
        ResearchController.initialize(project, run_dir, budget_cap=8)

        sse_server.reset(_scenario_c_policy)
        ctrl = ResearchController(run_dir)
        budget = _make_budget(cell_dir / "budget.sqlite", f"scC-{arm_name}")
        try:
            runtime = runtime_cls(ctrl, session_id=f"scC-{arm_name}", max_experiments=3, max_decisions=6)
            client = client_cls(
                sse_server.url,
                "local-eval-model",
                api_key="synthetic-placeholder",
                request_budget=budget,
                diagnostics_dir=cell_dir / "diagnostics",
            )
            result = runtime.run(client, trusted_local=True)

            first_ctx = _extract_last_user_context(sse_server.bodies[0]["messages"])
            h2_id = ctrl.manifest["candidate_hypothesis_ids"][1]
            h2_record = ctrl.store.get("hypothesis", h2_id)
            actions = [r["body"]["action"]["kind"] for r in runtime.records("action_completed")]
            v2_judgments = [
                j
                for j in ctrl.store.list("judgment")
                if j["hypothesis_id"] == h2_id and j["hypothesis_version"] == 2
            ]
            store_check = ctrl.store.verify()
            finalist = result.get("finalist") or {}
            arms[arm_name] = {
                "planner_status": result["planner"]["status"],
                "planner_reason": result["planner"]["reason"],
                "scope_mapping_in_prompt": "scope_mapping" in first_ctx,
                "action_surface_in_prompt": "action_surface" in first_ctx,
                "primary_dev_scope_id": (first_ctx.get("scope_mapping") or {}).get("primary_dev_scope_id"),
                "action_sequence": actions,
                "revision_count": sum(1 for a in actions if a == "revise_hypothesis"),
                "execution_count": len(result["development"]["executions"]),
                "h2_id": h2_id,
                "h2_final_version": h2_record["version"],
                "v2_judgment_recorded": bool(v2_judgments),
                "v2_primary_judgment": next(
                    (j["new_judgment"] for j in v2_judgments if j["scope"] == "dev:slice:s9"),
                    None,
                ),
                "finalist_hypothesis_id": finalist.get("hypothesis_id"),
                "finalist_hypothesis_version": finalist.get("hypothesis_version"),
                "store_verify_ok": bool(store_check["ok"]),
            }
        finally:
            budget.close()
            ctrl.close()

    base = arms["baseline_weak_schema"]
    hard = arms["hardened_typed_contract"]
    return {
        "description": "Scope-aware revision-to-retest trajectory on paired-unit-ci/v2 (polynomial_project)",
        "arms": arms,
        "deltas": {
            "revision_count_delta": hard["revision_count"] - base["revision_count"],
            "h2_version_delta": hard["h2_final_version"] - base["h2_final_version"],
            "v2_judgment_unlocked": (not base["v2_judgment_recorded"]) and hard["v2_judgment_recorded"],
            "hardened_completed_expected_trajectory": (
                hard["action_sequence"]
                == ["execute_candidate", "revise_hypothesis", "execute_candidate", "stop_planning"]
                and hard["store_verify_ok"]
                and hard["v2_judgment_recorded"]
            ),
        },
    }


def run_benchmark() -> dict[str, Any]:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="popper_eval_contract_") as td:
        work_dir = Path(td)
        sse_server = _LocalSSEServer(_scenario_b_policy)
        try:
            scenario_a = run_scenario_a(work_dir, sse_server)
            scenario_b = run_scenario_b(work_dir, sse_server)
            scenario_c = run_scenario_c(work_dir, sse_server)
        finally:
            sse_server.close()
    return {
        "schema": "eval-contract-revision/v1",
        "offline_zero_network": True,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "scenario_a": scenario_a,
        "scenario_b": scenario_b,
        "scenario_c": scenario_c,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=None, help="Optional path to write JSON benchmark report")
    args = parser.parse_args()

    report = run_benchmark()
    rendered = json.dumps(report, indent=2, ensure_ascii=False)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
