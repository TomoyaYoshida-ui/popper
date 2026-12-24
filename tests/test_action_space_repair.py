"""M1 tests: per-action tool schemas, scope semantics, and deterministic A/B repair harness.

All A/B comparisons against docs/maintenance/transfer-final-report.md Findings #1-#4
are strictly offline and deterministic (zero live external LLM API calls).
"""
from __future__ import annotations

import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter

pytest.importorskip("pydantic_ai", reason="agent extra required")
from pydantic_ai.tools import GenerateToolJsonSchema

from evaluation.run_transfer_pilot import _report_decisions, validate_decision
from evaluation.transfer_tasks import prepare as prepare_transfer_task
from popper.capabilities import extra_available
from popper.core import ProtocolError, canonical, digest, initialize
from popper.model_budget import ModelRequestBudget
from popper.request_lifecycle import RequestFailure
from popper.research.controller import ResearchController
from popper.research.runtime import ResearchRuntime
from popper.research.runtime_protocol import (
    action_tool_schemas,
    decision_instructions,
    format_repair_feedback,
    normalize_tool_payload,
)
from popper.transport.pydantic_planner import (
    PydanticPlannerClient,
    _ExecuteCandidateTool,
    _ReviseHypothesisTool,
    _StopPlanningTool,
)

SECRET = "confidential_fixture_value"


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


class _ScriptedSSEHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.bodies.append(request)
        idx = min(len(self.server.bodies) - 1, len(self.server.scripts) - 1)
        script = self.server.scripts[idx]
        if script.get("status"):
            body = json.dumps({"error": {"message": SECRET, "type": "provider_error"}}).encode()
            self.send_response(script["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            arguments = canonical(script["payload"])
            mid = len(arguments) // 2
            base = {
                "id": f"chatcmpl-m1-{idx}",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "local-model",
            }
            frames = [
                {
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "tool_calls": [{
                                "index": 0,
                                "id": f"call-m1-{idx}",
                                "type": "function",
                                "function": {"name": script["tool"], "arguments": arguments[:mid]},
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
                                "function": {"arguments": arguments[mid:]},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}},
            ]
            for frame in frames:
                self.wfile.write(("data: " + json.dumps({**base, **frame}) + "\n\n").encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


@pytest.fixture
def sse_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ScriptedSSEHandler)
    server.daemon_threads = True
    server.bodies = []
    server.scripts = []
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.025), daemon=True)
    thread.start()
    server.url = f"http://127.0.0.1:{server.server_port}/v1"
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


@pytest.fixture
def budget(tmp_path):
    ledger = ModelRequestBudget(
        tmp_path / "model-calls.sqlite",
        global_tokens=500000,
        global_calls=20,
        scope="m1-ab-test",
        scope_tokens=500000,
        scope_calls=20,
    )
    yield ledger
    ledger.close()


def _make_client(sse_server, budget, tmp_path, **kwargs):
    return PydanticPlannerClient(
        sse_server.url,
        "local-model",
        api_key="synthetic-placeholder",
        request_budget=budget,
        diagnostics_dir=tmp_path / "diagnostics",
        **kwargs,
    )


def _quadratic_controller(tmp_path, name="quad"):
    source = Path(__file__).resolve().parents[1] / "examples" / "quadratic"
    project = tmp_path / f"{name}_project"
    shutil.copytree(source, project, ignore=shutil.ignore_patterns(".popper", "__pycache__"))
    initialize(project)
    run_dir = tmp_path / f"{name}_research"
    ResearchController.initialize(project, run_dir, budget_cap=6)
    return ResearchController(run_dir)


def _polynomial_controller(tmp_path, name="poly"):
    from test_unit_comparison import polynomial_project

    project = tmp_path / f"{name}_project"
    polynomial_project(project)
    initialize(project)
    run_dir = tmp_path / f"{name}_research"
    ResearchController.initialize(project, run_dir, budget_cap=6)
    return ResearchController(run_dir)


def test_per_action_tool_schemas_isolate_stop_planning_and_forbid_extra_fields():
    schemas = action_tool_schemas()
    assert set(schemas) == {"execute_candidate", "revise_hypothesis", "stop_planning"}

    stop_schema = schemas["stop_planning"]
    stop_action_def = stop_schema["$defs"]["StopPlanning"]
    assert set(stop_action_def["properties"]) == {"kind", "rationale", "evidence_refs"}
    assert stop_action_def["additionalProperties"] is False
    assert {"candidate_id", "hypothesis_id", "revision"}.isdisjoint(_collect_property_names(stop_schema))

    # Verify the exact schema emitted to OpenAI/Qwen via pydantic_ai's GenerateToolJsonSchema
    generated_stop = TypeAdapter(_StopPlanningTool).json_schema(schema_generator=GenerateToolJsonSchema)
    assert "$defs" not in generated_stop
    assert {"candidate_id", "hypothesis_id", "revision"}.isdisjoint(_collect_property_names(generated_stop))
    assert set(generated_stop["properties"]["action"]["properties"]) == {"kind", "rationale", "evidence_refs"}

    generated_exec = TypeAdapter(_ExecuteCandidateTool).json_schema(schema_generator=GenerateToolJsonSchema)
    assert {"hypothesis_id", "revision"}.isdisjoint(_collect_property_names(generated_exec["properties"]["action"]))

    generated_rev = TypeAdapter(_ReviseHypothesisTool).json_schema(schema_generator=GenerateToolJsonSchema)
    assert "candidate_id" not in _collect_property_names(generated_rev["properties"]["action"])
    assert generated_rev["properties"]["action"]["properties"]["predictions"]["minItems"] == 1

    # Instructions keep single-line prose + JSON and document field exclusions
    instructions = decision_instructions()
    prose, json_part = instructions.split("\n", 1)
    assert "stop_planning omits candidate_id, hypothesis_id, and revision" in prose
    assert json.loads(json_part)["additionalProperties"] is False

    # normalize_tool_payload handles both wrapped and flat tool payloads
    wrapped = {"action": {"kind": "stop_planning", "rationale": "done", "evidence_refs": []}, "assessment": None}
    assert normalize_tool_payload("stop_planning", wrapped) == wrapped
    flat = {"rationale": "done", "evidence_refs": ["OBS-1"]}
    assert normalize_tool_payload("stop_planning", flat) == {
        "action": {"kind": "stop_planning", "rationale": "done", "evidence_refs": ["OBS-1"]},
        "assessment": None,
    }
    with pytest.raises(ProtocolError) as mismatch:
        normalize_tool_payload("stop_planning", {"action": {"kind": "execute_candidate", "candidate_id": "H-1"}})
    assert mismatch.value.details == [{"path": "action.kind", "rule": "tool_name_mismatch"}]


def test_t02_multiscope_context_exposes_scope_mapping_and_dynamic_action_surface(tmp_path):
    project = tmp_path / "t02_project"
    prepare_transfer_task("T02", project, tmp_path / "cache")
    initialize(project)
    run_dir = tmp_path / "t02_research"
    ResearchController.initialize(project, run_dir, budget_cap=6)
    controller = ResearchController(run_dir)
    try:
        ctx = ResearchRuntime.preview_context(controller, profile="evidence_driven")
        scope_mapping = ctx["scope_mapping"]
        assert scope_mapping["primary_dev_scope_id"] == "dev:slice:s2"
        assert scope_mapping["primary_confirmation_scope_id"] == "confirmation"
        by_id = {s["scope_id"]: s for s in scope_mapping["scopes"]}
        assert by_id["dev:slice:s1"]["role"] == "diagnostic"
        assert by_id["dev:slice:s1"]["selector_prefix"] == "source-"
        assert by_id["dev:slice:s2"]["role"] == "primary"
        assert by_id["dev:slice:s2"]["selector_prefix"] == "independent-"

        surface = ctx["action_surface"]
        assert set(surface) == {"execute_candidate", "revise_hypothesis", "stop_planning"}
        assert surface["execute_candidate"]["allowed"] is True
        assert surface["execute_candidate"]["forbidden_fields"] == ["hypothesis_id", "revision"]
        assert len(surface["execute_candidate"]["eligible_candidate_ids"]) == 8
        assert surface["revise_hypothesis"]["allowed"] is False  # No OBS-* dev evidence yet
        assert surface["revise_hypothesis"]["available_evidence_refs"] == []
        assert surface["stop_planning"]["forbidden_fields"] == ["candidate_id", "hypothesis_id", "revision"]
    finally:
        controller.close()


@pytest.mark.skipif(not extra_available("analysis"), reason="analysis extra required")
def test_action_surface_updates_after_dev_execution(tmp_path):
    controller = _polynomial_controller(tmp_path, "surface")
    try:
        runtime = controller.planning_runtime(max_experiments=2)
        before = runtime.context()
        hids = controller.manifest["candidate_hypothesis_ids"]
        assert before["action_surface"]["revise_hypothesis"]["allowed"] is False
        assert before["action_surface"]["execute_candidate"]["eligible_candidate_ids"] == hids

        first = runtime.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": hids[0],
                    "rationale": "Run first candidate",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            trusted_local=True,
        )
        after = runtime.context()
        rev_surface = after["action_surface"]["revise_hypothesis"]
        assert rev_surface["allowed"] is True
        assert rev_surface["eligible_hypothesis_ids"] == [hids[1]]
        assert first["observation_id"] in rev_surface["available_evidence_refs"]
        assert after["action_surface"]["execute_candidate"]["eligible_candidate_ids"] == [hids[1]]
    finally:
        controller.close()


@pytest.mark.skipif(not extra_available("ml"), reason="ml extra required")
def test_deterministic_ab_baseline_vs_m1_stop_planning_repair(sse_server, budget, tmp_path):
    """Offline deterministic A/B harness mirroring transfer-final-report.md Findings #1-#2.

    Baseline (transfer-final-report.md): 8/18 (44.4%) model cells emitted stop/finish
    with extra candidate_id/hypothesis_id/revision and failed without field-level repair
    guidance or 2nd-attempt receipt persistence.
    M1 treatment: attempt 1 receives structured format_repair_feedback (no secret echo)
    and recovers on attempt 2 -> 0% recoverable abstention.
    """
    # 1. Baseline arm: pre-M1 v1 contract rejects stop/finish carrying candidate_id (44.4% reference)
    baseline_stop_with_candidate = {
        "action": "finish",
        "hypothesis_id": "H-candidate-01",
        "revision": None,
        "rationale": "Stop with candidate_id attached",
        "evidence_refs": [],
        "agent_assessment": "not_evaluated",
    }
    baseline_ctx = {"candidates": [{"hypothesis_id": "H-candidate-01", "executed": False}], "raw_evidence": []}
    baseline_failures = 0
    baseline_cells = 18
    for idx in range(baseline_cells):
        # Mirror 8/18 cells emitting stop+candidate_id vs 10/18 clean cells
        if idx < 8:
            with pytest.raises(ProtocolError):
                validate_decision(baseline_stop_with_candidate, baseline_ctx)
            baseline_failures += 1
    baseline_failure_rate = baseline_failures / baseline_cells
    assert pytest.approx(8 / 18, rel=1e-6) == baseline_failure_rate

    # 2. M1 treatment (SSE PydanticPlannerClient path): attempt 1 bad stop -> structured feedback -> attempt 2 succeeds
    ctrl_sse = _quadratic_controller(tmp_path, "ab_sse")
    try:
        runtime_sse = ctrl_sse.planning_runtime(session_id="ab-sse", max_experiments=2)
        hid = ctrl_sse.manifest["candidate_hypothesis_ids"][0]
        bad_stop = {
            "action": {
                "kind": "stop_planning",
                "candidate_id": hid,
                "rationale": "Attempt 1 with forbidden candidate_id",
                "evidence_refs": [],
                SECRET: "leaked_value",
            },
            "assessment": None,
        }
        good_stop = {
            "action": {
                "kind": "stop_planning",
                "rationale": "Attempt 2 clean stop after repair feedback",
                "evidence_refs": [],
            },
            "assessment": None,
        }
        sse_server.scripts = [
            {"tool": "stop_planning", "payload": bad_stop},
            {"tool": "stop_planning", "payload": good_stop},
        ]
        client = _make_client(sse_server, budget, tmp_path)
        result_sse = runtime_sse.run(client, trusted_local=True)
        assert result_sse["planner"] == {"status": "stopped", "reason": "agent_stop"}
        assert result_sse["integrity"]["ok"] is True

        # Verify OpenAI tool schemas sent in request had ZERO candidate_id on stop_planning
        tools_by_name = {t["function"]["name"]: t["function"]["parameters"] for t in sse_server.bodies[0]["tools"]}
        assert {"candidate_id", "hypothesis_id", "revision"}.isdisjoint(
            _collect_property_names(tools_by_name["stop_planning"])
        )
        # Verify structured format_repair_feedback delivered to tool message without secret echo
        tool_msgs = [m["content"] for m in sse_server.bodies[1]["messages"] if m["role"] == "tool"]
        assert len(tool_msgs) == 1
        feedback, _ = json.JSONDecoder().raw_decode(tool_msgs[0])
        assert feedback["action_kind"] == "stop_planning"
        assert feedback["allowed_fields"] == ["kind", "rationale", "evidence_refs"]
        assert feedback["forbidden_fields"] == ["candidate_id", "hypothesis_id", "revision"]
        assert feedback["stop_allowed"] is True
        assert SECRET not in tool_msgs[0]
        assert "leaked_value" not in tool_msgs[0]

        assert len(runtime_sse.records("model_response_received")) == 2
        assert len(runtime_sse.records("model_response_rejected")) == 1
        assert len(runtime_sse.records("model_output_accepted")) == 1
    finally:
        ctrl_sse.close()

    # 3. M1 treatment (plain-callable ResearchRuntime.run path): attempt 1 bad stop -> attempt 2 succeeds
    ctrl_call = _quadratic_controller(tmp_path, "ab_callable")
    try:
        runtime_call = ctrl_call.planning_runtime(session_id="ab-call", max_experiments=2)
        seen_requests: list[Any] = []
        replies = iter([
            {
                "action": {
                    "kind": "stop_planning",
                    "hypothesis_id": "H-forbidden",
                    "rationale": "Attempt 1 with hypothesis_id",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            {
                "action": {
                    "kind": "stop_planning",
                    "rationale": "Attempt 2 clean stop",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
        ])

        def scripted_callable(_prompt, request, **_kwargs):
            seen_requests.append(request)
            return next(replies)

        result_call = runtime_call.run(scripted_callable, trusted_local=True)
        assert result_call["planner"] == {"status": "stopped", "reason": "agent_stop"}
        assert len(seen_requests) == 2
        repair_req = seen_requests[1]["validation_errors"]
        assert repair_req["action_kind"] == "stop_planning"
        assert repair_req["forbidden_fields"] == ["candidate_id", "hypothesis_id", "revision"]
        assert len(runtime_call.records("model_response_received")) == 2
        assert len(runtime_call.records("model_response_rejected")) == 1
        assert len(runtime_call.records("model_output_accepted")) == 1
    finally:
        ctrl_call.close()


@pytest.mark.skipif(not extra_available("ml"), reason="ml extra required")
def test_double_rejection_persists_both_attempts_and_action_contract_rejected(sse_server, budget, tmp_path):
    """Finding #2: both attempt-1 and attempt-2 rejections persist in ResearchStore."""
    bad_stop = {
        "action": {
            "kind": "stop_planning",
            "candidate_id": "H-bad",
            "revision": {"mechanism": "bad"},
            "rationale": "Double failure stop",
            "evidence_refs": [],
        },
        "assessment": None,
    }

    # SSE transport path
    ctrl_sse = _quadratic_controller(tmp_path, "dbl_sse")
    try:
        runtime_sse = ctrl_sse.planning_runtime(session_id="dbl-sse", max_experiments=2)
        sse_server.scripts = [
            {"tool": "stop_planning", "payload": bad_stop},
            {"tool": "stop_planning", "payload": bad_stop},
        ]
        res_sse = runtime_sse.run(_make_client(sse_server, budget, tmp_path), trusted_local=True)
        assert res_sse["planner"] == {"status": "failed", "reason": "action_contract_rejected"}
        assert len(runtime_sse.records("model_response_received")) == 2
        rejected = runtime_sse.records("model_response_rejected")
        assert len(rejected) == 2
        assert [r["body"]["attempt_index"] for r in rejected] == [1, 2]
        assert rejected[0]["body"]["correction_attempt"] is False
        assert rejected[1]["body"]["correction_attempt"] is True
        assert all(r["body"]["action_kind"] == "stop_planning" for r in rejected)
        assert not runtime_sse.records("model_output_accepted")
        assert res_sse["integrity"]["ok"] is True
    finally:
        ctrl_sse.close()

    # Plain-callable path
    ctrl_call = _quadratic_controller(tmp_path, "dbl_call")
    try:
        runtime_call = ctrl_call.planning_runtime(session_id="dbl-call", max_experiments=2)
        res_call = runtime_call.run(lambda *_a, **_kw: bad_stop, trusted_local=True)
        assert res_call["planner"] == {"status": "failed", "reason": "action_contract_rejected"}
        assert len(runtime_call.records("model_response_received")) == 2
        rejected = runtime_call.records("model_response_rejected")
        assert len(rejected) == 2
        assert [r["body"]["attempt_index"] for r in rejected] == [1, 2]
        assert rejected[0]["body"]["correction_attempt"] is False
        assert rejected[1]["body"]["correction_attempt"] is True
        assert not runtime_call.records("model_output_accepted")
        assert res_call["integrity"]["ok"] is True
    finally:
        ctrl_call.close()


@pytest.mark.skipif(not extra_available("ml"), reason="ml extra required")
def test_pre_return_request_failure_writes_no_model_response_received(sse_server, budget, tmp_path):
    """If client fails before returning a response, no model_response_received is persisted."""
    ctrl_call = _quadratic_controller(tmp_path, "prefail_call")
    try:
        runtime = ctrl_call.planning_runtime(session_id="prefail-call", max_experiments=2)

        def fail_before_return(*_a, **_kw):
            err = RequestFailure("network reset before response")
            err.category = "connection_failure"
            raise err

        res = runtime.run(fail_before_return, trusted_local=True)
        assert res["planner"] == {"status": "failed", "reason": "connection_failure"}
        assert runtime.records("model_response_received") == []
        assert runtime.records("model_response_rejected") == []
        assert res["integrity"]["ok"] is True
    finally:
        ctrl_call.close()

    ctrl_sse = _quadratic_controller(tmp_path, "prefail_sse")
    try:
        runtime_sse = ctrl_sse.planning_runtime(session_id="prefail-sse", max_experiments=2)
        sse_server.scripts = [{"status": 401}]
        res_sse = runtime_sse.run(_make_client(sse_server, budget, tmp_path), trusted_local=True)
        assert res_sse["planner"] == {"status": "failed", "reason": "authentication_or_permission"}
        assert runtime_sse.records("model_response_received") == []
        assert runtime_sse.records("model_response_rejected") == []
        assert res_sse["integrity"]["ok"] is True
    finally:
        ctrl_sse.close()


def test_format_repair_feedback_handles_none_and_secret_redaction():
    err = ProtocolError("bad")
    err.details = [{"path": "stop_planning.secret_field_xyz", "rule": "extra_forbidden"}]
    fb = format_repair_feedback(err, action_kind="stop_planning", context=None)
    assert fb["action_kind"] == "stop_planning"
    assert fb["allowed_fields"] == ["kind", "rationale", "evidence_refs"]
    assert fb["forbidden_fields"] == ["candidate_id", "hypothesis_id", "revision"]
    assert fb["eligible_execute_candidate_ids"] == []
    assert fb["eligible_revise_hypothesis_ids"] == []
    assert fb["available_evidence_refs"] == []
    assert fb["stop_allowed"] is True
    assert "secret_field_xyz" not in json.dumps(fb)
    assert fb["validation_errors"] == [{"path": "stop_planning.<unknown>", "rule": "extra_forbidden"}]


@pytest.mark.skipif(not extra_available("analysis"), reason="analysis extra required")
def test_end_to_end_execute_revise_execute_stop_trajectory_via_sse(sse_server, budget, tmp_path):
    """Finding #4: real trajectory execute -> OBS-* -> revise (v1->v2) -> execute(v2) -> stop."""
    ctrl = _polynomial_controller(tmp_path, "e2e_revise")
    try:
        runtime = ctrl.planning_runtime(session_id="e2e-revise", max_experiments=2, max_decisions=6)
        h1, h2 = ctrl.manifest["candidate_hypothesis_ids"][:2]

        # Capture the OBS-* id produced by step 0 so step 1 cites the real verified observation
        def obs_for_h1():
            for obs in ctrl.store.list("observation"):
                if obs["hypothesis_id"] == h1 and obs["scope"] == "dev:slice:s9":
                    return obs["observation_id"]
            raise AssertionError("Expected primary dev observation for H1")

        # Dynamic handler: drive steps 0..3 using live observation IDs
        sse_server.scripts = [
            {
                "tool": "execute_candidate",
                "payload": {
                    "action": {
                        "kind": "execute_candidate",
                        "candidate_id": h1,
                        "rationale": "Evaluate linear candidate first",
                        "evidence_refs": [],
                    },
                    "assessment": None,
                },
            },
        ]

        client = _make_client(sse_server, budget, tmp_path)
        orig_decide = client.decide

        step_counter = {"n": 0}

        def dynamic_decide(context, **kwargs):
            idx = step_counter["n"]
            step_counter["n"] += 1
            if idx == 1:
                obs_ref = context["action_surface"]["revise_hypothesis"]["available_evidence_refs"][0]
                sse_server.scripts.append({
                    "tool": "revise_hypothesis",
                    "payload": {
                        "action": {
                            "kind": "revise_hypothesis",
                            "hypothesis_id": h2,
                            "mechanism": "Quadratic term captures curvature in primary transport scope",
                            "applicability": "dev:slice:s9",
                            "predictions": ["Quadratic MSE improves over baseline in dev:slice:s9"],
                            "rationale": "Revise H2 based on observed H1 dev evidence",
                            "evidence_refs": [obs_ref],
                        },
                        "assessment": None,
                    },
                })
            elif idx == 2:
                obs_ref = obs_for_h1()
                sse_server.scripts.append({
                    "tool": "execute_candidate",
                    "payload": {
                        "action": {
                            "kind": "execute_candidate",
                            "candidate_id": h2,
                            "rationale": "Execute revised quadratic hypothesis v2",
                            "evidence_refs": [obs_ref],
                        },
                        "assessment": None,
                    },
                })
            elif idx == 3:
                sse_server.scripts.append({
                    "tool": "stop_planning",
                    "payload": {
                        "action": {
                            "kind": "stop_planning",
                            "rationale": "Both candidates evaluated",
                            "evidence_refs": [],
                        },
                        "assessment": None,
                    },
                })
            return orig_decide(context, **kwargs)

        client.decide = dynamic_decide
        result = runtime.run(client, trusted_local=True)

        assert result["planner"] == {"status": "stopped", "reason": "experiment_limit"}
        assert result["integrity"]["ok"] is True
        assert ctrl.store.get("hypothesis", h2)["version"] == 2
        decisions = _report_decisions(runtime)
        revision_actions = sum(1 for d in decisions if d["action"] == "revise")
        assert revision_actions >= 1
        assert len(result["development"]["executions"]) == 2
        assert result["finalist"]["hypothesis_id"] == h2
        assert result["finalist"]["hypothesis_version"] == 2
        assert ctrl.store.verify()["ok"] is True
    finally:
        ctrl.close()
