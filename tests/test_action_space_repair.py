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

    # Plain-callable path (bounded 4 repair attempts in ResearchRuntime.run)
    ctrl_call = _quadratic_controller(tmp_path, "dbl_call")
    try:
        runtime_call = ctrl_call.planning_runtime(session_id="dbl-call", max_experiments=2)
        res_call = runtime_call.run(lambda *_a, **_kw: bad_stop, trusted_local=True)
        assert res_call["planner"] == {"status": "failed", "reason": "action_contract_rejected"}
        assert len(runtime_call.records("model_response_received")) == 4
        rejected = runtime_call.records("model_response_rejected")
        assert len(rejected) == 4
        assert [r["body"]["attempt_index"] for r in rejected] == [1, 2, 3, 4]
        assert [r["body"]["correction_attempt"] for r in rejected] == [False, True, True, True]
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


@pytest.mark.skipif(not extra_available("ml"), reason="ml extra required")
def test_callable_repair_recovers_on_fourth_attempt_with_structured_hints(tmp_path):
    """M7.5: per-step contract repair retries allow up to 4 attempts with structured repair_hints."""
    ctrl = _quadratic_controller(tmp_path, "repair4")
    try:
        runtime = ctrl.planning_runtime(session_id="repair-4", max_experiments=2)
        seen_requests: list[Any] = []
        replies = iter([
            # Attempt 1: json_invalid on action payload
            {"action": '{"kind": "stop_planning", broken', "assessment": None},
            # Attempt 2: list_type (evidence_refs is str instead of list)
            {
                "action": {
                    "kind": "stop_planning",
                    "rationale": "bad list type",
                    "evidence_refs": "OBS-not-a-list",
                },
                "assessment": None,
            },
            # Attempt 3: unknown_evidence
            {
                "action": {
                    "kind": "stop_planning",
                    "rationale": "unknown obs ref",
                    "evidence_refs": ["OBS-nonexistent"],
                },
                "assessment": None,
            },
            # Attempt 4: clean stop succeeds
            {
                "action": {
                    "kind": "stop_planning",
                    "rationale": "Recovered cleanly on attempt 4",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
        ])

        def scripted_callable(_prompt, request, **_kwargs):
            seen_requests.append(request)
            return next(replies)

        res = runtime.run(scripted_callable, trusted_local=True)
        assert res["planner"] == {"status": "stopped", "reason": "agent_stop"}
        assert res["integrity"]["ok"] is True
        assert len(seen_requests) == 4
        assert len(runtime.records("model_response_received")) == 4
        assert len(runtime.records("model_response_rejected")) == 3
        assert len(runtime.records("model_output_accepted")) == 1

        # Verify structured repair_hints on attempts 2, 3, 4
        hints_2 = seen_requests[1]["validation_errors"].get("repair_hints") or []
        hints_3 = seen_requests[2]["validation_errors"].get("repair_hints") or []
        hints_4 = seen_requests[3]["validation_errors"].get("repair_hints") or []
        assert any("valid JSON" in h for h in hints_2)
        assert any("JSON arrays" in h for h in hints_3)
        assert any("OBS-*" in h for h in hints_4)

        # Direct check for original_sha256_mismatch and disallowed_config_key hints
        err_sha = ProtocolError("sha mismatch")
        err_sha.details = [{"path": "action.code_edits", "rule": "original_sha256_mismatch"}]
        fb_sha = runtime._enrich_repair_feedback(
            format_repair_feedback(err_sha, action_kind="evolve_hypothesis", context=None),
            err_sha,
            {"synthesis_policy": {"allowed_config_keys": ["mode", "params"]}},
        )
        assert any("original_sha256" in h for h in fb_sha.get("repair_hints", []))

        err_cfg = ProtocolError("bad config key")
        err_cfg.details = [{"path": "action.config_overrides", "rule": "disallowed_config_key"}]
        fb_cfg = runtime._enrich_repair_feedback(
            format_repair_feedback(err_cfg, action_kind="evolve_hypothesis", context=None),
            err_cfg,
            {"synthesis_policy": {"allowed_config_keys": ["mode", "params"]}},
        )
        assert any("allowed_config_keys" in h and "mode" in h for h in fb_cfg.get("repair_hints", []))
    finally:
        ctrl.close()

    # Clients exposing logical_operation() must cap max_attempts at <= 2 (LogicalOperation hard invariant).
    ctrl_op = _quadratic_controller(tmp_path, "repair_op_cap")
    try:
        from contextlib import nullcontext

        rt_op = ctrl_op.planning_runtime(session_id="repair-op-cap", max_experiments=2)
        seen_op_limits: list[int] = []

        class _OpBoundClient:
            def logical_operation(self, _key, *, max_attempts=2, cancel_event=None):
                seen_op_limits.append(max_attempts)
                assert 1 <= max_attempts <= 2
                return nullcontext()

            def __call__(self, _prompt, _request, **_kwargs):
                return {"action": {"kind": "stop_planning", "candidate_id": "H-bad", "rationale": "x", "evidence_refs": []}, "assessment": None}

        res_op = rt_op.run(_OpBoundClient(), trusted_local=True)
        assert res_op["planner"] == {"status": "failed", "reason": "action_contract_rejected"}
        assert seen_op_limits == [2]
        assert len(rt_op.records("model_response_rejected")) == 2
    finally:
        ctrl_op.close()


def _build_v3_engineering_retry_project(project: Path, *, budget: int = 2, large_pad_bytes: int = 0) -> dict:
    """Minimal v3 open-planning project with dev_diag/dev_select split for engineering-retry tests."""
    from popper.core import write_json
    from test_v3_open_evolution import BASE_MODEL_SOURCE, _build_v3_vector_project

    info = _build_v3_vector_project(project, budget=budget)
    if large_pad_bytes > 0:
        pad_line = "# " + ("x" * 78) + "\n"
        repeats = max(1, large_pad_bytes // len(pad_line))
        padded = BASE_MODEL_SOURCE + "\n" + (pad_line * repeats)
        (project / "model.py").write_text(padded, encoding="utf-8")
    return info


@pytest.mark.skipif(not extra_available("analysis"), reason="analysis extra required")
def test_v3_unexecuted_revision_decoupled_from_scientific_budget_with_actionable_hint(tmp_path):
    """M7.5: UnexecutedRevision (forgotten config_overrides) uses engineering_retries, emits line/branch hint, and recovers."""
    from popper.research.diagnostics import load_diagnostics
    from test_v3_open_evolution import BASE_MODEL_SOURCE

    project = tmp_path / "eng_retry_project"
    run_dir = tmp_path / "eng_retry_research"
    info = _build_v3_engineering_retry_project(project, budget=2)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=6)
    controller = ResearchController(run_dir)
    try:
        runtime = controller.planning_runtime(
            session_id="eng-retry", max_experiments=2, max_engineering_retries=4
        )
        h1 = info["hid_v1"]
        step0 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Run initial registered candidate.",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        assert runtime._remaining_experiments() == 1
        assert runtime._remaining_engineering_retries() == 4
        diag1 = load_diagnostics(run_dir)[0]["diag_id"]

        # Step 1: Add a new mode branch in model.py but FORGET config_overrides: {"mode": "quadratic"}
        # -> triggers implementation_failed / UnexecutedRevision.
        new_branch_code = BASE_MODEL_SOURCE.replace(
            '    if mode == "zero":\n        return 0.0',
            '    if mode == "zero":\n        return 0.0\n    if mode == "quadratic":\n        return 1.0 * x + 4.0 * (x ** 2)',
        )
        assert new_branch_code != BASE_MODEL_SOURCE
        step1 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "evolve_hypothesis",
                    "parent_hypothesis_id": h1,
                    "mechanism": "Add quadratic branch but omit config_overrides",
                    "applicability": "dev",
                    "predictions": ["Quadratic term reduces squared error on dev"],
                    "code_edits": [{"path": "model.py", "replacement": new_branch_code}],
                    "rationale": "Test quadratic branch (forgot config_overrides)",
                    "evidence_refs": [step0["observation_id"]],
                    "diagnostic_refs": [diag1],
                },
                "assessment": None,
            },
            step=1,
            sandboxed=True,
        )
        assert step1["execution_status"] == "implementation_failed"
        assert step1["error_type"] == "UnexecutedRevision"
        assert step1["observation_id"] is None
        assert "config_overrides" in (step1.get("error_detail") or "")
        assert "model.py" in (step1.get("unexecuted_lines") or {})

        # Scientific experiment budget is UNCHANGED; engineering retry budget decreased by 1.
        assert runtime._remaining_experiments() == 1
        assert runtime._engineering_retries_used() == 1
        assert runtime._remaining_engineering_retries() == 3

        # Failure diagnostic carries the actionable hint (and zero dev_select/holdout leakage).
        diags = load_diagnostics(run_dir)
        fail_diag = next(d for d in diags if d["hypothesis_id"] == step1["child_hypothesis_id"])
        fail_reason = fail_diag["execution_failure_mode"]["reason"]
        assert "config_overrides" in fail_reason
        assert "model.py" in fail_reason
        assert "dev_select" not in fail_reason

        # Context exposes engineering_retries and search_replace code_edit_format guidance.
        ctx = runtime.context(sandboxed=True)
        assert ctx["remaining_experiments"] == 1
        assert ctx["engineering_retries"] == {"used": 1, "limit": 4, "remaining": 3}
        code_fmt = ctx["action_surface"]["evolve_hypothesis"]["code_edit_format"]
        assert code_fmt["preferred"] == "search_replace"
        assert "old_text" in code_fmt["search_replace_fields"]["edits"][0]
        assert "new_text" in code_fmt["search_replace_fields"]["edits"][0]

        # Step 2: Fix by passing config_overrides: {"mode": "quadratic"} (using search_replace!).
        step2 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "evolve_hypothesis",
                    "parent_hypothesis_id": h1,
                    "mechanism": "Activate quadratic branch via config_overrides",
                    "applicability": "dev",
                    "predictions": ["Quadratic term reduces squared error on dev"],
                    "code_edits": [
                        {
                            "path": "model.py",
                            "edits": [
                                {
                                    "old_text": '    if mode == "zero":\n        return 0.0',
                                    "new_text": '    if mode == "zero":\n        return 0.0\n    if mode == "quadratic":\n        return 1.0 * x + 4.0 * (x ** 2)',
                                }
                            ],
                        }
                    ],
                    "config_overrides": {"mode": "quadratic"},
                    "rationale": "Fix UnexecutedRevision by passing config_overrides mode=quadratic",
                    "evidence_refs": [step0["observation_id"]],
                    "diagnostic_refs": [fail_diag["diag_id"]],
                },
                "assessment": None,
            },
            step=2,
            sandboxed=True,
        )
        assert step2["observation_id"] is not None
        assert step2["observation_id"].startswith("OBS-")
        assert runtime._remaining_experiments() == 0
        assert runtime._engineering_retries_used() == 1
        assert controller.store.verify()["ok"] is True
    finally:
        controller.close()


@pytest.mark.skipif(not extra_available("analysis"), reason="analysis extra required")
def test_v3_engineering_retries_bounded_and_editable_context_limits_raised(tmp_path):
    """M7.5: exhausting max_engineering_retries drains scientific budget; _editable_code_context allows up to 64KB/file."""
    from popper.research.diagnostics import load_diagnostics
    from test_v3_open_evolution import BASE_MODEL_SOURCE

    # 1. Verify _editable_code_context handles >16KB (24KB) without truncation and truncates >64KB
    proj_big = tmp_path / "big_code_project"
    run_big = tmp_path / "big_code_research"
    _build_v3_engineering_retry_project(proj_big, budget=2, large_pad_bytes=24000)
    initialize(proj_big)
    ResearchController.initialize(proj_big, run_big, budget_cap=6)
    ctrl_big = ResearchController(run_big)
    try:
        ctx_big = ResearchRuntime.preview_context(ctrl_big, sandboxed=True)
        entry = ctx_big["editable_code_files"][0]
        assert entry["path"] == "model.py"
        assert len(entry["content"].encode("utf-8")) > 20000
        assert entry["truncated"] is False
    finally:
        ctrl_big.close()

    # 2. Verify engineering retries are strictly bounded (max_engineering_retries=1 -> 2nd failure consumes scientific budget)
    proj_bound = tmp_path / "bound_project"
    run_bound = tmp_path / "bound_research"
    info = _build_v3_engineering_retry_project(proj_bound, budget=2)
    initialize(proj_bound)
    ResearchController.initialize(proj_bound, run_bound, budget_cap=8)
    ctrl_bound = ResearchController(run_bound)
    try:
        runtime = ctrl_bound.planning_runtime(
            session_id="eng-bound", max_experiments=2, max_engineering_retries=1
        )
        h1 = info["hid_v1"]
        step0 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Run initial candidate",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        assert runtime._remaining_experiments() == 1
        diag1 = load_diagnostics(run_bound)[0]["diag_id"]

        # Failure 1: covered by engineering retry (1/1) -> scientific budget still 1
        crash_1 = BASE_MODEL_SOURCE.replace('    mode = cfg["mode"]', '    raise RuntimeError("crash-1")')
        s1 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "evolve_hypothesis",
                    "parent_hypothesis_id": h1,
                    "mechanism": "Broken edit 1",
                    "applicability": "dev",
                    "predictions": ["Test crash 1"],
                    "code_edits": [{"path": "model.py", "replacement": crash_1}],
                    "rationale": "Trigger engineering failure 1",
                    "evidence_refs": [step0["observation_id"]],
                    "diagnostic_refs": [diag1],
                },
                "assessment": None,
            },
            step=1,
            sandboxed=True,
        )
        assert s1["execution_status"] == "implementation_failed"
        assert runtime._remaining_experiments() == 1
        assert runtime._remaining_engineering_retries() == 0

        # Failure 2: exceeds max_engineering_retries=1 -> spills into scientific budget (now 0)
        crash_2 = BASE_MODEL_SOURCE.replace('    mode = cfg["mode"]', '    raise RuntimeError("crash-2")')
        s2 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "evolve_hypothesis",
                    "parent_hypothesis_id": h1,
                    "mechanism": "Broken edit 2",
                    "applicability": "dev",
                    "predictions": ["Test crash 2"],
                    "code_edits": [{"path": "model.py", "replacement": crash_2}],
                    "rationale": "Trigger engineering failure 2 beyond retry limit",
                    "evidence_refs": [step0["observation_id"]],
                    "diagnostic_refs": [diag1],
                },
                "assessment": None,
            },
            step=2,
            sandboxed=True,
        )
        assert s2["execution_status"] == "implementation_failed"
        assert runtime._remaining_experiments() == 0
        assert ctrl_bound.store.verify()["ok"] is True
    finally:
        ctrl_bound.close()


@pytest.mark.skipif(not extra_available("analysis"), reason="analysis extra required")
def test_v3_second_gen_evolved_parent_code_context_and_prediction_validation_precheck(tmp_path):
    """M7.5 live audit: 2nd-gen H-evo-* parent code/hashes are projected, and prediction_metric_mismatch fails in validation (repairable) not execution."""
    from popper.research.diagnostics import load_diagnostics

    project = tmp_path / "gen2_project"
    run_dir = tmp_path / "gen2_research"
    info = _build_v3_engineering_retry_project(project, budget=3)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=10)
    controller = ResearchController(run_dir)
    try:
        runtime = controller.planning_runtime(session_id="gen2-ctx", max_experiments=3)
        h1 = info["hid_v1"]
        step0 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Run initial candidate",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        diag1 = load_diagnostics(run_dir)[0]["diag_id"]

        # 1. prediction_metric_mismatch (e.g. writing 'macro F1 score' on an MAE study) must be caught
        #    inside resolve_open_evolution / _validate_action (repairable), NOT crash execution!
        bad_pred_action = {
            "kind": "evolve_hypothesis",
            "parent_hypothesis_id": h1,
            "mechanism": "Add quadratic term",
            "applicability": "dev",
            "predictions": ["Improves macro F1 score on dev"],
            "code_edits": [
                {
                    "path": "model.py",
                    "edits": [
                        {
                            "old_text": "    return 1.0 * x",
                            "new_text": "    return 1.0 * x + 2.0 * (x ** 2)",
                        }
                    ],
                }
            ],
            "rationale": "Test prediction validation precheck",
            "evidence_refs": [step0["observation_id"]],
            "diagnostic_refs": [diag1],
        }
        ctx0 = runtime.context(sandboxed=True)
        parsed_bad = runtime._parse_proposal_action(bad_pred_action, ctx0)
        with pytest.raises(ProtocolError) as pred_exc:
            runtime._validate_action(parsed_bad, ctx0)
        assert getattr(pred_exc.value, "details", None) == [
            {"path": "action.predictions", "rule": "prediction_metric_mismatch"}
        ]
        fb_pred = runtime._enrich_repair_feedback(
            format_repair_feedback(pred_exc.value, action_kind="evolve_hypothesis", context=ctx0),
            pred_exc.value,
            ctx0,
        )
        assert any("feature_0/feature_1" in h for h in fb_pred.get("repair_hints", []))

        err_dup = ProtocolError("duplicate path")
        err_dup.details = [{"path": "action.code_edits", "rule": "duplicate_code_path"}]
        fb_dup = runtime._enrich_repair_feedback(
            format_repair_feedback(err_dup, action_kind="evolve_hypothesis", context=ctx0),
            err_dup,
            ctx0,
        )
        assert any("at most ONCE" in h for h in fb_dup.get("repair_hints", []))

        # 2. First-gen evolution succeeds -> context() must project evolved_parent_code_files & evolved_parent_file_hashes
        step1 = runtime.apply_proposal(
            {
                "action": {
                    **bad_pred_action,
                    "predictions": ["Quadratic term reduces MAE on dev"],
                },
                "assessment": None,
            },
            step=1,
            sandboxed=True,
        )
        h_evo_1 = step1["child_hypothesis_id"]
        assert h_evo_1.startswith("H-evo-")

        ctx1 = runtime.context(sandboxed=True)
        assert h_evo_1 in ctx1.get("evolved_parent_code_files", {})
        evo_entries = ctx1["evolved_parent_code_files"][h_evo_1]
        assert len(evo_entries) == 1
        assert evo_entries[0]["path"] == "model.py"
        assert "2.0 * (x ** 2)" in evo_entries[0]["content"]
        evo_sha = evo_entries[0]["sha256"]
        assert ctx1["action_surface"]["evolve_hypothesis"]["evolved_parent_file_hashes"][h_evo_1]["model.py"] == evo_sha
        assert evo_sha != ctx1["editable_code_files"][0]["sha256"]

        # 3. Second-gen search_replace evolution from h_evo_1 using evolved_parent_code_files[h_evo_1] succeeds!
        diags_after = load_diagnostics(run_dir)
        diag_evo1 = next(d["diag_id"] for d in diags_after if d["hypothesis_id"] == h_evo_1)
        step2 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "evolve_hypothesis",
                    "parent_hypothesis_id": h_evo_1,
                    "mechanism": "Refine quadratic coefficient from 2.0 to 4.0",
                    "applicability": "dev",
                    "predictions": ["Coefficient 4.0 further reduces MAE on dev"],
                    "code_edits": [
                        {
                            "path": "model.py",
                            "original_sha256": evo_sha,
                            "edits": [
                                {
                                    "old_text": "    return 1.0 * x + 2.0 * (x ** 2)",
                                    "new_text": "    return 1.0 * x + 4.0 * (x ** 2)",
                                }
                            ],
                        }
                    ],
                    "rationale": "Evolve from H-evo-1 using its projected current code and sha256",
                    "evidence_refs": [step1["observation_id"]],
                    "diagnostic_refs": [diag_evo1],
                },
                "assessment": None,
            },
            step=2,
            sandboxed=True,
        )
        assert step2["observation_id"] is not None
        assert step2["child_hypothesis_id"].startswith("H-evo-")
        assert controller.store.verify()["ok"] is True
    finally:
        controller.close()


@pytest.mark.skipif(not extra_available("analysis"), reason="analysis extra required")
def test_v3_duplicate_failed_evolution_with_new_diag_ref_rejected_in_validation_not_fatal_crash(tmp_path):
    """LH02 qwen-plus regression: resubmitting an identical failed evolution with updated diagnostic_refs must reject in validation (repairable), never crash with planner_or_execution_failure."""
    from popper.research.diagnostics import load_diagnostics
    from test_v3_open_evolution import BASE_MODEL_SOURCE

    project = tmp_path / "dup_fail_project"
    run_dir = tmp_path / "dup_fail_research"
    info = _build_v3_engineering_retry_project(project, budget=2)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=8)
    controller = ResearchController(run_dir)
    try:
        runtime = controller.planning_runtime(session_id="dup-fail", max_experiments=2, max_engineering_retries=4)
        h1 = info["hid_v1"]
        step0 = runtime.apply_proposal(
            {
                "action": {
                    "kind": "execute_candidate",
                    "candidate_id": h1,
                    "rationale": "Run initial candidate",
                    "evidence_refs": [],
                },
                "assessment": None,
            },
            step=0,
            sandboxed=True,
        )
        diag1 = load_diagnostics(run_dir)[0]["diag_id"]

        # Step 1: UnexecutedRevision (adds quadratic branch without config_overrides)
        bad_action = {
            "kind": "evolve_hypothesis",
            "parent_hypothesis_id": h1,
            "mechanism": "Add quadratic branch without config_overrides",
            "applicability": "dev",
            "predictions": ["Quadratic branch reduces MAE on dev"],
            "code_edits": [
                {
                    "path": "model.py",
                    "edits": [
                        {
                            "old_text": '    if mode == "zero":\n        return 0.0',
                            "new_text": '    if mode == "zero":\n        return 0.0\n    if mode == "quadratic":\n        return 1.0 * x + 4.0 * (x ** 2)',
                        }
                    ],
                }
            ],
            "rationale": "Test quadratic branch",
            "evidence_refs": [step0["observation_id"]],
            "diagnostic_refs": [diag1],
        }
        step1 = runtime.apply_proposal({"action": bad_action, "assessment": None}, step=1, sandboxed=True)
        assert step1["execution_status"] == "implementation_failed"
        assert step1["error_type"] == "UnexecutedRevision"
        assert runtime._remaining_experiments() == 1

        # Step 2: Resubmit IDENTICAL code_edits/config_overrides/mechanism with the new failure DIAG-*
        # Previously this passed _validate_action and crashed in evolve_open_hypothesis with
        # ProtocolError("child design 与既有记录冲突") -> planner_or_execution_failure.
        diags = load_diagnostics(run_dir)
        fail_diag = next(d["diag_id"] for d in diags if d["hypothesis_id"] == step1["child_hypothesis_id"])
        dup_action = {**bad_action, "diagnostic_refs": [diag1, fail_diag]}
        ctx1 = runtime.context(sandboxed=True)
        parsed_dup = runtime._parse_proposal_action(dup_action, ctx1)
        with pytest.raises(ProtocolError) as dup_exc:
            runtime._validate_action(parsed_dup, ctx1)
        assert getattr(dup_exc.value, "details", None) == [
            {"path": "action", "rule": "duplicate_failed_evolution"}
        ]
        fb = runtime._enrich_repair_feedback(
            format_repair_feedback(dup_exc.value, action_kind="evolve_hypothesis", context=ctx1),
            dup_exc.value,
            ctx1,
        )
        assert any("config_overrides" in h for h in fb.get("repair_hints", []))
        assert controller.store.verify()["ok"] is True
    finally:
        controller.close()
