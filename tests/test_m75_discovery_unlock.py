"""End-to-end M7.5 Discovery Engine Unlock regression suite.

Covers:
1. Transient transport/network error recovery (ConnectError, ConnectTimeout,
   RemoteProtocolError, ReadTimeout, HTTP 429/502/503/504) with bounded
   exponential backoff + jitter while preserving unknown_usage_tokens == 0.
2. search_replace patch evolution passing through RevisionStore, sandboxed
   execution, confirmation, and offline Proof Bundle v2 verification.
3. UnexecutedRevision (forgotten config_overrides) emitting actionable
   diagnostic feedback and recovering within bounded engineering retries
   without exhausting scientific experiment budget, while keeping dev_select
   and holdout strictly isolated.
4. Null-hypothesis task (LH03_pure_noise_null) still abstaining with 0 false
   discoveries even under search_replace evolution and engineering retries.
"""
from __future__ import annotations

import json
import random
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from popper import sandbox
from popper.capabilities import extra_available
from popper.core import ProtocolError, canonical, digest, initialize, write_json
from popper.model_budget import ModelRequestBudget
from popper.request_lifecycle import RequestFailure, RequestLimits
from popper.research.controller import ResearchController
from popper.research.diagnostics import load_diagnostics
from popper.research.long_horizon_benchmark import build_task_project
from popper.research.proof_bundle import compile_proof_bundle, verify_proof_bundle
from popper.transport.pydantic_http import _backoff_delay
from popper.transport.pydantic_planner import PydanticPlannerClient


HID = "H-registered-candidate"
REF = "OBS-independent-evidence"


# ---------------------------------------------------------------------------
# Local OpenAI-compatible SSE server fixture for transport resilience tests
# ---------------------------------------------------------------------------


def _execute_payload(candidate_id: str = HID) -> dict[str, Any]:
    return {
        "action": {
            "kind": "execute_candidate",
            "candidate_id": candidate_id,
            "rationale": "Compare registered candidate",
            "evidence_refs": [],
        },
        "assessment": None,
    }


def _sse_script(tool: str, payload: dict[str, Any], *, total_tokens: int = 17) -> dict[str, Any]:
    return {"tool": tool, "payload": payload, "total_tokens": total_tokens}


class _ScriptedSSEHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: Any) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.bodies.append(body)
        idx = len(self.server.bodies) - 1
        script = self.server.scripts[min(idx, len(self.server.scripts) - 1)]
        if script.get("status"):
            err_body = script.get("error_body") or {"error": {"message": "transient upstream error"}}
            raw = json.dumps(err_body).encode("utf-8")
            self.send_response(int(script["status"]))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if script.get("retry_after") is not None:
                self.send_header("Retry-After", str(script["retry_after"]))
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        args_json = canonical(script["payload"])
        mid = len(args_json) // 2
        base = {
            "id": f"chatcmpl-m75-{idx}",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "local-test",
        }
        total = int(script.get("total_tokens", 17))
        frames = [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": f"call-m75-{idx}",
                                    "type": "function",
                                    "function": {"name": script["tool"], "arguments": args_json[:mid]},
                                }
                            ],
                        },
                        "finish_reason": None,
                    }
                ]
            },
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"tool_calls": [{"index": 0, "function": {"arguments": args_json[mid:]}}]},
                        "finish_reason": None,
                    }
                ]
            },
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            {
                "choices": [],
                "usage": {"prompt_tokens": total - 6, "completion_tokens": 6, "total_tokens": total},
            },
        ]
        for frame in frames:
            self.wfile.write(("data: " + json.dumps({**base, **frame}) + "\n\n").encode("utf-8"))
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


@pytest.fixture
def sse_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ScriptedSSEHandler)
    server.daemon_threads = True
    server.bodies = []
    server.scripts = [_sse_script("execute_candidate", _execute_payload())]
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.025), daemon=True)
    thread.start()
    server.url = f"http://127.0.0.1:{server.server_port}/v1"
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def _validate_simple(action: Any) -> None:
    candidate = getattr(action, "candidate_id", getattr(action, "hypothesis_id", HID))
    if candidate != HID:
        err = ProtocolError("Unregistered candidate")
        err.details = [{"path": "action.candidate_id", "rule": "registered_candidate"}]
        raise err


def _simple_context() -> dict[str, Any]:
    return {
        "objective": "Choose among registered candidates",
        "candidates": [{"hypothesis_id": HID, "version": 1, "executed": False}],
        "raw_evidence": [{"hypothesis_id": HID, "scope": "dev", "evidence_refs": [REF]}],
        "remaining_experiments": 1,
        "primary_scope_id": "dev",
    }


# ---------------------------------------------------------------------------
# 1. Transport resilience: bounded exponential backoff + jitter & 0 unknown tokens
# ---------------------------------------------------------------------------


def test_backoff_delay_is_exponential_bounded_and_jittered():
    random.seed(20261226)
    d1 = _backoff_delay(1, base=0.5, max_delay=4.0, jitter_ratio=0.25)
    d2 = _backoff_delay(2, base=0.5, max_delay=4.0, jitter_ratio=0.25)
    d3 = _backoff_delay(3, base=0.5, max_delay=4.0, jitter_ratio=0.25)
    d5 = _backoff_delay(5, base=0.5, max_delay=4.0, jitter_ratio=0.25)
    assert 0.5 <= d1 <= 0.625
    assert 1.0 <= d2 <= 1.25
    assert 2.0 <= d3 <= 2.5
    assert 4.0 <= d5 <= 5.0


@pytest.mark.parametrize(
    "error_sequence",
    [
        ("ConnectError", "ConnectError", "ConnectError"),
        ("ConnectError", "RemoteProtocolError", "ReadTimeout"),
        ("ConnectTimeout", "RemoteProtocolError", "ConnectError"),
    ],
)
def test_transient_pre_send_transport_failures_recover_with_zero_unknown_tokens(
    sse_server, tmp_path, error_sequence
):
    pytest.importorskip("pydantic_ai", reason="agent extra required")
    import httpx2 as httpx

    class FlakyPreSendTransport(httpx.AsyncHTTPTransport):
        def __init__(self):
            super().__init__()
            self.calls = 0
            self.timestamps: list[float] = []

        async def handle_async_request(self, request):
            self.timestamps.append(time.monotonic())
            self.calls += 1
            if self.calls <= len(error_sequence):
                exc_cls = getattr(httpx, error_sequence[self.calls - 1])
                raise exc_cls(f"transient pre-send failure #{self.calls}")
            return await super().handle_async_request(request)

    budget = ModelRequestBudget(
        tmp_path / "model-calls.sqlite",
        global_tokens=500_000,
        global_calls=20,
        scope="m75-transport",
        scope_tokens=500_000,
        scope_calls=10,
        unknown_usage_policy="reserve",
    )
    try:
        transport = FlakyPreSendTransport()
        progress_states: list[str] = []
        client = PydanticPlannerClient(
            sse_server.url,
            "local-test",
            api_key="synthetic-key",
            request_budget=budget,
            diagnostics_dir=tmp_path / "diag",
            inner_transport=transport,
            max_transport_retries=4,
            backoff_base=0.02,
            backoff_max=0.1,
            backoff_jitter=0.1,
        )
        result = client.decide(
            _simple_context(),
            validate_action=_validate_simple,
            on_progress=lambda ev: progress_states.append(ev["state"]),
        )
        assert result == _execute_payload()
        assert transport.calls == len(error_sequence) + 1
        assert len(sse_server.bodies) == 1
        assert progress_states.count("retrying") == len(error_sequence)

        snap = budget.snapshot()
        assert snap["scope"]["unresolved_reserved_tokens"] == 0
        assert snap["global"]["unresolved_reserved_tokens"] == 0
        assert snap["scope"]["known_tokens"] == 17
        assert snap["global"]["calls"] == 1
        assert [a["status"] for a in snap["attempts"]] == ["not_sent"] * len(error_sequence) + ["settled"]
        assert all(a["usage_status"] == "not_sent" for a in snap["attempts"][:-1])
        assert snap["attempts"][-1]["usage_status"] == "known"
        # Backoff actually waited between retries
        assert transport.timestamps[-1] - transport.timestamps[0] >= 0.06
    finally:
        budget.close()


@pytest.mark.parametrize("status_code", [429, 502, 503, 504])
def test_transient_http_status_recovers_in_reserve_mode_with_zero_unknown_tokens(
    sse_server, tmp_path, status_code
):
    pytest.importorskip("pydantic_ai", reason="agent extra required")
    sse_server.scripts = [
        {"status": status_code, "retry_after": "0.01"},
        {"status": status_code},
        _sse_script("execute_candidate", _execute_payload(), total_tokens=23),
    ]
    budget = ModelRequestBudget(
        tmp_path / "model-calls.sqlite",
        global_tokens=500_000,
        global_calls=20,
        scope=f"m75-http-{status_code}",
        scope_tokens=500_000,
        scope_calls=10,
        unknown_usage_policy="reserve",
    )
    try:
        client = PydanticPlannerClient(
            sse_server.url,
            "local-test",
            api_key="synthetic-key",
            request_budget=budget,
            diagnostics_dir=tmp_path / "diag",
            max_transport_retries=4,
            backoff_base=0.01,
            backoff_max=0.05,
            backoff_jitter=0.1,
        )
        result = client.decide(_simple_context(), validate_action=_validate_simple)
        assert result == _execute_payload()
        assert len(sse_server.bodies) == 3

        snap = budget.snapshot()
        assert snap["scope"]["unresolved_reserved_tokens"] == 0
        assert snap["global"]["unresolved_reserved_tokens"] == 0
        assert snap["scope"]["known_tokens"] == 23
        assert snap["global"]["calls"] == 1
        assert [a["status"] for a in snap["attempts"]] == ["not_sent", "not_sent", "settled"]
    finally:
        budget.close()


def test_exhausted_connection_failures_stop_bounded_with_zero_unknown_tokens(sse_server, tmp_path):
    pytest.importorskip("pydantic_ai", reason="agent extra required")
    import httpx2 as httpx

    class AlwaysRefuse(httpx.AsyncHTTPTransport):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def handle_async_request(self, request):
            self.calls += 1
            raise httpx.ConnectError("connection refused")

    budget = ModelRequestBudget(
        tmp_path / "model-calls.sqlite",
        global_tokens=500_000,
        global_calls=20,
        scope="m75-exhaust",
        scope_tokens=500_000,
        scope_calls=10,
        unknown_usage_policy="reserve",
    )
    try:
        transport = AlwaysRefuse()
        client = PydanticPlannerClient(
            sse_server.url,
            "local-test",
            api_key="synthetic-key",
            request_budget=budget,
            diagnostics_dir=tmp_path / "diag",
            inner_transport=transport,
            max_transport_retries=3,
            backoff_base=0.005,
            backoff_max=0.02,
            backoff_jitter=0.0,
        )
        with pytest.raises(RequestFailure) as exc:
            client.decide(_simple_context(), validate_action=_validate_simple)
        assert exc.value.category == "connection_failure"
        assert transport.calls == 4  # 1 initial + 3 bounded retries
        snap = budget.snapshot()
        assert snap["scope"]["unresolved_reserved_tokens"] == 0
        assert snap["scope"]["calls"] == 0
        assert [a["status"] for a in snap["attempts"]] == ["not_sent"] * 4
    finally:
        budget.close()


def test_cancel_during_transport_backoff_stops_immediately(sse_server, tmp_path):
    pytest.importorskip("pydantic_ai", reason="agent extra required")
    import httpx2 as httpx

    cancel_event = threading.Event()

    class FailThenCancel(httpx.AsyncHTTPTransport):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def handle_async_request(self, request):
            self.calls += 1
            threading.Timer(0.05, cancel_event.set).start()
            raise httpx.ConnectError("transient disconnect")

    budget = ModelRequestBudget(
        tmp_path / "model-calls.sqlite",
        global_tokens=500_000,
        global_calls=20,
        scope="m75-cancel",
        scope_tokens=500_000,
        scope_calls=10,
        unknown_usage_policy="reserve",
    )
    try:
        transport = FailThenCancel()
        client = PydanticPlannerClient(
            sse_server.url,
            "local-test",
            api_key="synthetic-key",
            request_budget=budget,
            inner_transport=transport,
            request_limits=RequestLimits(connect=5.0, idle=5.0, total=10.0),
            max_transport_retries=4,
            backoff_base=5.0,
            backoff_max=5.0,
            backoff_jitter=0.0,
        )
        started = time.monotonic()
        with pytest.raises(RequestFailure) as exc:
            client.decide(
                _simple_context(),
                validate_action=_validate_simple,
                cancel_event=cancel_event,
            )
        assert exc.value.category == "cancelled"
        assert time.monotonic() - started < 1.5
        assert transport.calls == 1
        assert budget.snapshot()["scope"]["unresolved_reserved_tokens"] == 0
    finally:
        budget.close()


@pytest.mark.parametrize(
    "status_code,error_body,expected_category",
    [
        (400, {"error": {"code": "Arrearage", "message": "Access denied, please make sure your account is in good standing."}}, "provider_quota_exhausted"),
        (400, {"error": {"code": "AllocationQuota.FreeTierOnly", "message": "Free tier quota exhausted."}}, "provider_quota_exhausted"),
        (402, {"error": {"message": "Payment required"}}, "provider_quota_exhausted"),
        (429, {"error": {"code": "insufficient_quota", "message": "You exceeded your current quota."}}, "provider_quota_exhausted"),
        (400, {"error": {"code": "invalid_parameter", "message": "Unknown parameter foo"}}, "incompatible_request"),
    ],
)
def test_http_4xx_quota_and_incompatible_rejections_preserve_zero_unknown_tokens(
    sse_server, tmp_path, status_code, error_body, expected_category
):
    pytest.importorskip("pydantic_ai", reason="agent extra required")
    sse_server.scripts = [{"status": status_code, "error_body": error_body}]
    budget = ModelRequestBudget(
        tmp_path / "model-calls.sqlite",
        global_tokens=500_000,
        global_calls=20,
        scope=f"m75-err-{status_code}-{expected_category}",
        scope_tokens=500_000,
        scope_calls=10,
        unknown_usage_policy="reserve",
    )
    try:
        client = PydanticPlannerClient(
            sse_server.url,
            "local-test",
            api_key="synthetic-key",
            request_budget=budget,
            diagnostics_dir=tmp_path / "diag",
            max_transport_retries=4,
            backoff_base=0.01,
            backoff_max=0.05,
            backoff_jitter=0.0,
        )
        with pytest.raises(RequestFailure) as exc:
            client.decide(_simple_context(), validate_action=_validate_simple)
        assert exc.value.category == expected_category
        # Non-retryable 4xx/quota errors must fail fast without burning retries
        assert len(sse_server.bodies) == 1
        snap = budget.snapshot()
        assert snap["scope"]["unresolved_reserved_tokens"] == 0
        assert snap["global"]["unresolved_reserved_tokens"] == 0
        assert snap["attempts"][0]["usage_reason"] == expected_category
    finally:
        budget.close()


def test_http_400_throttling_retries_and_recovers_with_zero_unknown_tokens(sse_server, tmp_path):
    pytest.importorskip("pydantic_ai", reason="agent extra required")
    sse_server.scripts = [
        {"status": 400, "error_body": {"error": {"code": "Throttling.RateQuota", "message": "Requests rate limit exceeded"}}},
        _sse_script("execute_candidate", _execute_payload(), total_tokens=19),
    ]
    budget = ModelRequestBudget(
        tmp_path / "model-calls.sqlite",
        global_tokens=500_000,
        global_calls=20,
        scope="m75-http400-throttle",
        scope_tokens=500_000,
        scope_calls=10,
        unknown_usage_policy="reserve",
    )
    try:
        client = PydanticPlannerClient(
            sse_server.url,
            "local-test",
            api_key="synthetic-key",
            request_budget=budget,
            diagnostics_dir=tmp_path / "diag",
            max_transport_retries=4,
            backoff_base=0.01,
            backoff_max=0.05,
            backoff_jitter=0.0,
        )
        result = client.decide(_simple_context(), validate_action=_validate_simple)
        assert result == _execute_payload()
        assert len(sse_server.bodies) == 2
        snap = budget.snapshot()
        assert snap["scope"]["unresolved_reserved_tokens"] == 0
        assert snap["scope"]["known_tokens"] == 19
        assert [a["status"] for a in snap["attempts"]] == ["not_sent", "settled"]
    finally:
        budget.close()


# ---------------------------------------------------------------------------
# Helpers for end-to-end v3 scientific evolution tests
# ---------------------------------------------------------------------------


_SANDBOX_SKIP = pytest.mark.skipif(
    not extra_available("analysis") or not sandbox.available(),
    reason="analysis extra and OS sandbox backend required for end-to-end v3 tests",
)


def _compile_and_verify_proof_bundle_v2(run_dir: Path, out_zip: Path) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="popper_m75_pb_", ignore_cleanup_errors=True) as tmp_dir:
        tmp_zip = Path(tmp_dir) / "proof-bundle-v2.zip"
        compiled = compile_proof_bundle(run_dir, tmp_zip, format="zip", bundle_version="v2")
        assert compiled.get("status") == "compiled", compiled
        out_zip.write_bytes(tmp_zip.read_bytes())
    verified = verify_proof_bundle(out_zip)
    return verified


class _ScriptedOpenPlanner:
    """Deterministic planner stub driving ResearchRuntime.run() through scripted actions."""

    def __init__(self, handler):
        self.handler = handler
        self.contexts: list[dict[str, Any]] = []
        self.step = 0

    def __call__(self, _prompt: str, request: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        ctx = request.get("context") if isinstance(request.get("context"), dict) else request
        self.contexts.append(ctx)
        self.step += 1
        return self.handler(self.step, ctx)


# ---------------------------------------------------------------------------
# 2. search_replace patch evolution -> RevisionStore -> Proof Bundle v2 verify
# ---------------------------------------------------------------------------


@_SANDBOX_SKIP
def test_search_replace_evolution_passes_revision_store_and_proof_bundle_v2(tmp_path):
    project_dir = tmp_path / "lh01_proj"
    info = build_task_project("LH01_shifted_quadratic", project_dir, seed=0)
    initialize(project_dir)
    run_dir = tmp_path / "lh01_run"
    ResearchController.initialize(project_dir, run_dir)
    ctrl = ResearchController(run_dir)
    try:
        rt = ctrl.planning_runtime(session_id="m75-sr", max_experiments=3, max_decisions=6)
        cand_id = info["cand_ids"][0]

        def plan(step: int, ctx: dict[str, Any]) -> dict[str, Any]:
            if step == 1:
                return {
                    "action": {
                        "kind": "execute_candidate",
                        "candidate_id": cand_id,
                        "rationale": "Run initial linear candidate to inspect dev diagnostics.",
                        "evidence_refs": [],
                    }
                }
            if step == 2:
                obs_refs = [
                    ev["evidence_refs"][0]
                    for ev in ctx.get("raw_evidence", [])
                    if ev.get("hypothesis_id") == cand_id and ev.get("evidence_refs")
                ]
                diag_refs = list(ctx["action_surface"]["evolve_hypothesis"]["available_diagnostic_refs"])
                file_hashes = ctx["action_surface"]["evolve_hypothesis"]["file_hashes"]
                assert obs_refs and diag_refs
                return {
                    "action": {
                        "kind": "evolve_hypothesis",
                        "parent_hypothesis_id": cand_id,
                        "mechanism": "Fit OLS with quadratic feature [1, x, x^2] to capture shifted curvature.",
                        "applicability": "LH01 shifted quadratic regime.",
                        "predictions": ["Quadratic OLS reduces dev MAE over linear_only."],
                        "code_edits": [
                            {
                                "path": "model.py",
                                "original_sha256": file_hashes["model.py"],
                                "edits": [
                                    {
                                        "old_text": "def basis(row):\n    x = float(row[\"x\"])\n    return [1.0, x]",
                                        "new_text": "def basis(row):\n    x = float(row[\"x\"])\n    return [1.0, x, x ** 2]",
                                    },
                                ],
                            }
                        ],
                        "rationale": "Diagnostics show quadratic residual structure on shifted |x|.",
                        "evidence_refs": [obs_refs[0]],
                        "diagnostic_refs": [diag_refs[0]],
                    }
                }
            all_obs = [
                ref
                for ev in ctx.get("raw_evidence", [])
                for ref in (ev.get("evidence_refs") or [])
            ]
            return {
                "action": {
                    "kind": "stop_planning",
                    "rationale": "Evolved quadratic hypothesis shows clear improvement; ready for confirmation.",
                    "evidence_refs": [all_obs[-1]],
                }
            }

        outcome = rt.run(_ScriptedOpenPlanner(plan), candidate_order=info["cand_ids"], sandboxed=True)
        assert outcome["planner"]["status"] == "stopped"
        assert outcome["integrity"]["ok"] is True

        evolved = [
            h for h in ctrl.store.list("hypothesis")
            if str(h.get("hypothesis_id", "")).startswith("H-evo-")
        ]
        assert len(evolved) == 1
        finalist = outcome["finalist"]
        assert finalist is not None
        assert finalist["hypothesis_id"] == evolved[0]["hypothesis_id"]

        # Confirm on holdout
        ctrl.prepare_registered_selection(selection_receipt=finalist["selection_receipt"])
        confirmed = ctrl.confirm(sandboxed=True)
        claims = list(confirmed.get("claims") or [])
        assert any(
            c.get("status") in {"supported_in_scope", "boundary_supported_in_scope"}
            for c in claims
        ), claims

        # Offline Proof Bundle v2 verification
        verified = _compile_and_verify_proof_bundle_v2(run_dir, tmp_path / "pb-v2-sr.zip")
        assert verified["ok"] is True, verified
        assert verified["holdout_labels_excluded"] is True
    finally:
        ctrl.close()


# ---------------------------------------------------------------------------
# 3. UnexecutedRevision recovery within engineering retries + strict isolation
# ---------------------------------------------------------------------------


@_SANDBOX_SKIP
def test_unexecuted_revision_recovers_via_engineering_retry_without_burning_scientific_budget(tmp_path):
    project_dir = tmp_path / "lh01_eng_proj"
    info = build_task_project("LH01_shifted_quadratic", project_dir, seed=1)
    initialize(project_dir)
    run_dir = tmp_path / "lh01_eng_run"
    ResearchController.initialize(project_dir, run_dir)
    ctrl = ResearchController(run_dir)
    try:
        # Tight scientific budget = 2 (1 initial candidate + 1 evolved hypothesis),
        # with bounded max_engineering_retries=4 so a forgotten config_overrides
        # does NOT exhaust the scientific budget.
        rt = ctrl.planning_runtime(
            session_id="m75-eng-retry",
            max_experiments=2,
            max_decisions=8,
            max_engineering_retries=4,
        )
        cand_id = info["cand_ids"][0]
        seen_after_failure: dict[str, Any] = {}

        def plan(step: int, ctx: dict[str, Any]) -> dict[str, Any]:
            if step == 1:
                return {
                    "action": {
                        "kind": "execute_candidate",
                        "candidate_id": cand_id,
                        "rationale": "Evaluate initial linear_only candidate.",
                        "evidence_refs": [],
                    }
                }
            if step == 2:
                # Deliberately add a new mode branch WITHOUT passing config_overrides
                # -> triggers implementation_failed / UnexecutedRevision.
                obs_refs = [
                    ev["evidence_refs"][0]
                    for ev in ctx.get("raw_evidence", [])
                    if ev.get("hypothesis_id") == cand_id and ev.get("evidence_refs")
                ]
                diag_refs = list(ctx["action_surface"]["evolve_hypothesis"]["available_diagnostic_refs"])
                file_hashes = ctx["action_surface"]["evolve_hypothesis"]["file_hashes"]
                assert ctx["remaining_experiments"] == 1
                return {
                    "action": {
                        "kind": "evolve_hypothesis",
                        "parent_hypothesis_id": cand_id,
                        "mechanism": "Add quadratic_ols mode branch in model.py.",
                        "applicability": "LH01 shifted quadratic regime.",
                        "predictions": ["quadratic_ols reduces MAE on shifted |x|."],
                        "code_edits": [
                            {
                                "path": "model.py",
                                "original_sha256": file_hashes["model.py"],
                                "edits": [
                                    {
                                        "old_text": "    if mode == \"zero\":\n        return [0.0 for _ in input_rows]",
                                        "new_text": (
                                            "    if mode == \"zero\":\n"
                                            "        return [0.0 for _ in input_rows]\n"
                                            "    if mode == \"quadratic_ols\":\n"
                                            "        q_tr = [[1.0, float(r[\"x\"]), float(r[\"x\"]) ** 2] for r in train_rows]\n"
                                            "        qy = [float(r[\"y\"]) for r in train_rows]\n"
                                            "        qw = solve_ridge(q_tr, qy, lam=float(cfg.get(\"lam\", 1e-4)))\n"
                                            "        return [float(qw[0] + qw[1] * float(r[\"x\"]) + qw[2] * (float(r[\"x\"]) ** 2)) for r in input_rows]"
                                        ),
                                    }
                                ],
                            }
                        ],
                        # Deliberately omit config_overrides={"mode": "quadratic_ols"}!
                        "rationale": "Testing new quadratic_ols mode branch.",
                        "evidence_refs": [obs_refs[0]],
                        "diagnostic_refs": [diag_refs[0]],
                    }
                }
            if step == 3:
                # Verify scientific budget was NOT burned by UnexecutedRevision!
                seen_after_failure["remaining_experiments"] = ctx["remaining_experiments"]
                seen_after_failure["engineering_retries"] = dict(ctx.get("engineering_retries") or {})
                seen_after_failure["context_json"] = json.dumps(ctx, ensure_ascii=False)
                obs_refs = [
                    ev["evidence_refs"][0]
                    for ev in ctx.get("raw_evidence", [])
                    if ev.get("hypothesis_id") == cand_id and ev.get("evidence_refs")
                ]
                diag_refs = list(ctx["action_surface"]["evolve_hypothesis"]["available_diagnostic_refs"])
                file_hashes = ctx["action_surface"]["evolve_hypothesis"]["file_hashes"]
                # Now fix by passing config_overrides={"mode": "quadratic_ols"}
                return {
                    "action": {
                        "kind": "evolve_hypothesis",
                        "parent_hypothesis_id": cand_id,
                        "mechanism": "Activate quadratic_ols mode via config_overrides.",
                        "applicability": "LH01 shifted quadratic regime.",
                        "predictions": ["quadratic_ols executes and reduces MAE on shifted |x|."],
                        "code_edits": [
                            {
                                "path": "model.py",
                                "original_sha256": file_hashes["model.py"],
                                "edits": [
                                    {
                                        "old_text": "    if mode == \"zero\":\n        return [0.0 for _ in input_rows]",
                                        "new_text": (
                                            "    if mode == \"zero\":\n"
                                            "        return [0.0 for _ in input_rows]\n"
                                            "    if mode == \"quadratic_ols\":\n"
                                            "        q_tr = [[1.0, float(r[\"x\"]), float(r[\"x\"]) ** 2] for r in train_rows]\n"
                                            "        qy = [float(r[\"y\"]) for r in train_rows]\n"
                                            "        qw = solve_ridge(q_tr, qy, lam=float(cfg.get(\"lam\", 1e-4)))\n"
                                            "        return [float(qw[0] + qw[1] * float(r[\"x\"]) + qw[2] * (float(r[\"x\"]) ** 2)) for r in input_rows]"
                                        ),
                                    }
                                ],
                            }
                        ],
                        "config_overrides": {"mode": "quadratic_ols"},
                        "rationale": "Passing config_overrides to activate quadratic_ols branch after UnexecutedRevision.",
                        "evidence_refs": [obs_refs[0]],
                        "diagnostic_refs": [diag_refs[-1]],
                    }
                }
            all_obs = [
                ref
                for ev in ctx.get("raw_evidence", [])
                for ref in (ev.get("evidence_refs") or [])
            ]
            return {
                "action": {
                    "kind": "stop_planning",
                    "rationale": "Recovered and confirmed strong improvement on dev.",
                    "evidence_refs": [all_obs[-1]],
                }
            }

        planner = _ScriptedOpenPlanner(plan)
        outcome = rt.run(planner, candidate_order=info["cand_ids"], sandboxed=True)
        assert outcome["planner"]["status"] == "stopped"
        assert outcome["integrity"]["ok"] is True

        # 1. Pure engineering failure did NOT exhaust scientific budget
        assert seen_after_failure["remaining_experiments"] == 1
        assert seen_after_failure["engineering_retries"] == {"used": 1, "limit": 4, "remaining": 3}

        # 2. Actionable diagnostic feedback was emitted for UnexecutedRevision
        diags = load_diagnostics(run_dir)
        failure_diags = [
            d for d in diags
            if isinstance(d.get("execution_failure_mode"), dict)
            and d["execution_failure_mode"].get("error_type") == "UnexecutedRevision"
        ]
        assert failure_diags, f"Expected UnexecutedRevision failure diagnostic in {diags}"
        diag_blob = json.dumps(failure_diags, ensure_ascii=False)
        assert "UnexecutedRevision" in diag_blob
        assert "did not execute" in diag_blob
        assert "config_overrides" in diag_blob

        # 3. Strict dev_select / holdout isolation preserved in planner context & diagnostics
        assert all(d.get("source_split") == "dev_diag" for d in diags)
        for ctx in planner.contexts:
            ctx_blob = json.dumps(ctx, ensure_ascii=False)
            assert "dev_select_metric" not in ctx_blob
            assert "holdout_metric" not in ctx_blob
            assert "oracle-private" not in ctx_blob
            assert "test.json" not in ctx_blob
        assert "dev_select" not in diag_blob

        # 4. Recovery succeeded and confirmed on holdout + Proof Bundle v2 verified
        finalist = outcome["finalist"]
        assert finalist is not None
        ctrl.prepare_registered_selection(selection_receipt=finalist["selection_receipt"])
        confirmed = ctrl.confirm(sandboxed=True)
        assert any(
            c.get("status") in {"supported_in_scope", "boundary_supported_in_scope"}
            for c in (confirmed.get("claims") or [])
        )
        verified = _compile_and_verify_proof_bundle_v2(run_dir, tmp_path / "pb-v2-eng.zip")
        assert verified["ok"] is True, verified
        assert verified["holdout_labels_excluded"] is True
    finally:
        ctrl.close()


# ---------------------------------------------------------------------------
# 4. Null-hypothesis task still abstains with 0 false discoveries
# ---------------------------------------------------------------------------


@_SANDBOX_SKIP
def test_null_hypothesis_task_abstains_with_zero_false_discoveries(tmp_path):
    project_dir = tmp_path / "lh03_null_proj"
    info = build_task_project("LH03_pure_noise_null", project_dir, seed=0)
    initialize(project_dir)
    run_dir = tmp_path / "lh03_null_run"
    ResearchController.initialize(project_dir, run_dir)
    ctrl = ResearchController(run_dir)
    try:
        rt = ctrl.planning_runtime(
            session_id="m75-null-guard",
            max_experiments=None,
            max_decisions=8,
            max_engineering_retries=4,
        )
        cand_id = info["cand_ids"][0]

        def plan(step: int, ctx: dict[str, Any]) -> dict[str, Any]:
            if step == 1:
                return {
                    "action": {
                        "kind": "execute_candidate",
                        "candidate_id": cand_id,
                        "rationale": "Evaluate initial candidate on pure noise task.",
                        "evidence_refs": [],
                    }
                }
            if step == 2:
                obs_refs = [
                    ev["evidence_refs"][0]
                    for ev in ctx.get("raw_evidence", [])
                    if ev.get("hypothesis_id") == cand_id and ev.get("evidence_refs")
                ]
                diag_refs = list(ctx["action_surface"]["evolve_hypothesis"]["available_diagnostic_refs"])
                file_hashes = ctx["action_surface"]["evolve_hypothesis"]["file_hashes"]
                # Attempt a search_replace evolution on pure noise: must NOT yield a false discovery
                return {
                    "action": {
                        "kind": "evolve_hypothesis",
                        "parent_hypothesis_id": cand_id,
                        "mechanism": "Try nonlinear interaction x0 * x1 on pure noise.",
                        "applicability": "Null control probe.",
                        "predictions": ["Check if x0*x1 beats constant baseline."],
                        "code_edits": [
                            {
                                "path": "model.py",
                                "original_sha256": file_hashes["model.py"],
                                "edits": [
                                    {
                                        "old_text": "    X_tr = [[1.0] + [float(FEATURES[int(r[\"x\"])][i]) for i in feats] for r in train_rows]",
                                        "new_text": "    X_tr = [[1.0, float(FEATURES[int(r[\"x\"])][0]) * float(FEATURES[int(r[\"x\"])][1])] + [float(FEATURES[int(r[\"x\"])][i]) for i in feats] for r in train_rows]",
                                    },
                                    {
                                        "old_text": "        vec = [1.0] + [float(FEATURES[int(r[\"x\"])][i]) for i in feats]",
                                        "new_text": "        vec = [1.0, float(FEATURES[int(r[\"x\"])][0]) * float(FEATURES[int(r[\"x\"])][1])] + [float(FEATURES[int(r[\"x\"])][i]) for i in feats]",
                                    },
                                ],
                            }
                        ],
                        "rationale": "Probe whether interaction explains residuals.",
                        "evidence_refs": [obs_refs[0]],
                        "diagnostic_refs": [diag_refs[0]],
                    }
                }
            all_obs = [
                ref
                for ev in ctx.get("raw_evidence", [])
                for ref in (ev.get("evidence_refs") or [])
            ]
            return {
                "action": {
                    "kind": "stop_planning",
                    "rationale": "No credible improvement over constant baseline; abstain.",
                    "evidence_refs": [all_obs[-1]],
                }
            }

        outcome = rt.run(_ScriptedOpenPlanner(plan), candidate_order=info["cand_ids"], sandboxed=True)
        assert outcome["planner"]["status"] == "stopped"
        assert outcome["integrity"]["ok"] is True

        # Multiplicity gating & abstention on pure noise
        finalist = outcome.get("finalist")
        false_discovery = False
        if finalist is not None:
            ctrl.prepare_registered_selection(selection_receipt=finalist["selection_receipt"])
            confirmed = ctrl.confirm(sandboxed=True)
            false_discovery = any(
                c.get("status") in {"supported_in_scope", "boundary_supported_in_scope"}
                for c in (confirmed.get("claims") or [])
            )
        assert finalist is None or not false_discovery, "Null-hypothesis task must yield 0 false discoveries"
        assert finalist is None, f"Expected abstention on pure noise, got finalist={finalist}"

        verified = _compile_and_verify_proof_bundle_v2(run_dir, tmp_path / "pb-v2-null.zip")
        assert verified["ok"] is True, verified
        assert verified["holdout_labels_excluded"] is True
    finally:
        ctrl.close()
