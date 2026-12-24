"""Black-box and adversarial tests for the DIAG-* manuscript, bound-draft, and MCP boundary (M4-1-G3)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from popper.chat import NUMERIC_CLAIM_REFUSAL, gate_numeric_claims
from popper.core import ProtocolError, initialize, read_json, write_json
from popper.mcp_server import MCPServer
from popper.research.bound_manuscript import _validate_input, materialize_bound_draft
from popper.research.controller import ResearchController
from popper.research.diagnostics import DIAG_SCHEMA, record_failure_diagnostic
from popper.research.evidence_binding import export_research_evidence
from popper.research.literature_context import workspace_evidence_ids
from popper.research.manuscript_gate import (
    GATE_FAILED,
    PASSED,
    cited_context_ids,
    enforce_manuscript_writing,
    load_known_manuscript_ids,
    validate_manuscript_writing,
)
from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project


DIAG_ID = "DIAG-0123456789abcdef"
KNOWN_WITH_DIAG = ("OBS-known1", "LIT-abc1", DIAG_ID)


def _seed_study_with_diag(tmp_path: Path) -> tuple[Path, Path, str, str]:
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    copy_registered_project(EXAMPLES / "ode-convergence", project)
    initialize(project)
    ResearchController.initialize(project, run_dir)
    c = ResearchController(run_dir)
    try:
        c.run(trusted_local=True, max_steps=2)
        final = c.confirm(trusted_local=True)
        obs_id = final["claims"][0]["observation_refs"][1]
        study_id = c.manifest["study_id"]
    finally:
        c.close()

    diag = record_failure_diagnostic(
        run_dir=run_dir,
        study_id=study_id,
        run_id="RUN-diag-1",
        design_id="D-1",
        hypothesis_id="H-1",
        evaluator_id="convergence-order-v1",
        error_type="SliceAttributionNote",
        stage="diagnostics",
        reason="Residual tail concentrated in high-step regime",
    )
    return project, run_dir, obs_id, diag["diag_id"]


def _mcp_call(server: MCPServer, tool_name: str, arguments: dict) -> dict:
    resp = server.handle_message({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    })
    assert "result" in resp, resp
    return resp["result"]["structuredContent"]


def test_qualitative_diag_citation_passes_and_unknown_diag_fails():
    # Qualitative attribution / motivation without numeric claims passes.
    qual_text = f"误差归因分析（[[ref:{DIAG_ID}]]）提示高方差切片可能需要进一步正则化。"
    res = validate_manuscript_writing(qual_text, known_ids=KNOWN_WITH_DIAG)
    assert res["passed"] is True
    assert res["status"] == PASSED
    assert DIAG_ID in res["cited_context_ids"]

    # Enforcer also passes for qualitative manuscript_json.
    ms = {
        "title": "诊断归因动机",
        "abstract": f"依据误差归因 {DIAG_ID} 调整候选结构。",
        "sections": [{"heading": "讨论", "body": "未报告数值效应结论。"}],
    }
    enforced = enforce_manuscript_writing(ms, known_ids=KNOWN_WITH_DIAG)
    assert enforced["passed"] is True

    # CJK-adjacent valid qualitative DIAG-* without spaces/punctuation passes.
    cjk_qual = f"误差归因见{DIAG_ID}的分析。"
    cjk_qual_res = validate_manuscript_writing(cjk_qual, known_ids=KNOWN_WITH_DIAG)
    assert cjk_qual_res["passed"] is True
    assert cjk_qual_res["status"] == PASSED
    assert DIAG_ID in cjk_qual_res["cited_context_ids"]

    # Unknown DIAG-* (including CJK-adjacent without spaces/punctuation) fails with "无效 id".
    unknown_id = "DIAG-ffffffffffffffff"
    for bad_text in (
        f"误差归因见 [[ref:{unknown_id}]]。",
        f"误差归因见{unknown_id}的分析。",
    ):
        bad_res = validate_manuscript_writing(bad_text, known_ids=KNOWN_WITH_DIAG)
        assert bad_res["passed"] is False
        assert bad_res["status"] == GATE_FAILED
        assert any(p["type"] == "无效 id" and p["text"] == unknown_id for p in bad_res["problems"])


@pytest.mark.parametrize(
    "text",
    [
        # Single-paragraph numeric claim with DIAG-* only
        f"确认准确率为 [[claim:C1]]95.3%[[/claim]]（[[ev:{DIAG_ID}]]）。",
        # [[claim:]]-wrapped decimal metric citing DIAG-* only
        f"开发集 MAE 为 [[claim:C2]]0.12[[/claim]]，见 [[ref:{DIAG_ID}]]。",
        # Multi-paragraph smuggling: OBS-* in paragraph 1, numeric claim + DIAG-* in paragraph 2
        f"基线结果已由 [[ev:OBS-known1]] 确认。\n\n改进模型使准确率提升 12.5%，依据 [[claim:C3]]0.15[[/claim]]（[[ev:{DIAG_ID}]]）。",
        # Same-paragraph sentence smuggling: OBS-* in sentence 1, numeric claim + DIAG-* in sentence 2
        f"基线观测见 [[ev:OBS-known1]]。随后 MAE 改善 [[claim:C4]]0.08[[/claim]]（{DIAG_ID}）。",
        # CJK-adjacent DIAG-* without spaces/punctuation smuggling across sections
        f"基线结果见 [[ev:OBS-known1]]。\n\n新方法准确率达到 [[claim:C5]]95.2%[[/claim]]，依据{DIAG_ID}的分析。",
        # Chinese and ASCII semicolon segment smuggling
        f"基线见 [[ev:OBS-known1]]；改进模型MAE为 0.12，见 [[ref:{DIAG_ID}]]。",
        f"基线见 [[ev:OBS-known1]]; 改进模型MAE为 [[claim:C6]]0.12[[/claim]]，见 [[ref:{DIAG_ID}]]。",
    ],
)
def test_numeric_claims_citing_only_diag_or_smuggled_across_segments_fail(text):
    res = validate_manuscript_writing(text, known_ids=KNOWN_WITH_DIAG)
    assert res["passed"] is False
    assert res["status"] == GATE_FAILED
    assert any(p["type"] == "诊断不可替代观察" for p in res["problems"])

    with pytest.raises(ProtocolError) as exc:
        enforce_manuscript_writing({"title": "T", "abstract": text, "sections": []}, known_ids=KNOWN_WITH_DIAG)
    assert exc.value.gate_status == GATE_FAILED


def test_numeric_claim_citing_obs_and_diag_together_in_same_segment_passes():
    text = (
        f"确认 MAE 改善 [[claim:C1]]0.18[[/claim]]（[[ev:OBS-known1]]），"
        f"误差分布特征见 [[ref:{DIAG_ID}]]。"
    )
    res = validate_manuscript_writing(text, known_ids=KNOWN_WITH_DIAG)
    assert res["passed"] is True
    assert res["status"] == PASSED
    assert set(cited_context_ids(text)) >= {"OBS-known1", DIAG_ID}


def test_mcp_popper_check_manuscript_enforces_diag_boundary_and_stdio_v2(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    project, run_dir, obs_id, diag_id = _seed_study_with_diag(ws)

    # load_known_manuscript_ids includes DIAG-* without reading test/oracle files
    known = load_known_manuscript_ids(project, run_dirs=(run_dir,))
    assert obs_id in known
    assert diag_id in known

    server = MCPServer([ws], default_project=project, default_run_dir=run_dir)

    # 1. Qualitative DIAG-* passes
    ok_res = _mcp_call(
        server,
        "popper_check_manuscript",
        {"text": f"诊断归因（{diag_id}）显示高步长区域残差偏大，故补充正则化实验。"},
    )
    assert ok_res["passed"] is True
    assert ok_res["status"] == PASSED

    # 2. Unknown DIAG-* fails
    unk_res = _mcp_call(
        server,
        "popper_check_manuscript",
        {"text": "诊断归因（DIAG-9999999999999999）提示残差集中。"},
    )
    assert unk_res["passed"] is False
    assert unk_res["status"] == GATE_FAILED
    assert any(p["type"] == "无效 id" for p in unk_res["problems"])

    # 3. Single-paragraph numeric claim with DIAG-* only fails
    single_fail = _mcp_call(
        server,
        "popper_check_manuscript",
        {"text": f"模型 MAE 为 [[claim:C1]]0.12[[/claim]]（[[ev:{diag_id}]]）。"},
    )
    assert single_fail["passed"] is False
    assert single_fail["status"] == GATE_FAILED
    assert any(p["type"] == "诊断不可替代观察" for p in single_fail["problems"])

    # 4. Multi-paragraph smuggling (OBS-* in para 1, DIAG-* + numeric claim in para 2) fails
    smuggle_fail = _mcp_call(
        server,
        "popper_check_manuscript",
        {
            "manuscript_json": {
                "title": "Boundary Check",
                "sections": [
                    {"heading": "Baseline", "body": f"确认结果基于 [[ev:{obs_id}]]。"},
                    {"heading": "Diagnostics", "body": f"新方法误差降低 [[claim:C2]]42.5%[[/claim]]（[[ev:{diag_id}]]）。"},
                ],
            }
        },
    )
    assert smuggle_fail["passed"] is False
    assert smuggle_fail["status"] == GATE_FAILED
    assert any(p["type"] == "诊断不可替代观察" for p in smuggle_fail["problems"])

    # 4b. CJK-adjacent DIAG-* without spaces/punctuation numeric smuggling + valid qualitative CJK-adjacent
    cjk_ok = _mcp_call(
        server,
        "popper_check_manuscript",
        {"text": f"误差归因见{diag_id}的分析。"},
    )
    assert cjk_ok["passed"] is True
    assert cjk_ok["status"] == PASSED

    cjk_smuggle = _mcp_call(
        server,
        "popper_check_manuscript",
        {
            "manuscript_json": {
                "title": "CJK Adjacent Boundary",
                "sections": [
                    {"heading": "Baseline", "body": f"确认观测见 [[ev:{obs_id}]]。"},
                    {"heading": "Claim", "body": f"新方法准确率达到 [[claim:C1]]95.2%[[/claim]]，依据{diag_id}的分析。"},
                ],
            }
        },
    )
    assert cjk_smuggle["passed"] is False
    assert cjk_smuggle["status"] == GATE_FAILED
    assert any(p["type"] == "诊断不可替代观察" for p in cjk_smuggle["problems"])

    semicolon_smuggle = _mcp_call(
        server,
        "popper_check_manuscript",
        {"text": f"基线见 [[ev:{obs_id}]]；改进模型MAE为 [[claim:C2]]0.12[[/claim]]，见 [[ref:{diag_id}]]。"},
    )
    assert semicolon_smuggle["passed"] is False
    assert semicolon_smuggle["status"] == GATE_FAILED
    assert any(p["type"] == "诊断不可替代观察" for p in semicolon_smuggle["problems"])

    # 5. Subprocess `popper mcp --mode v2` JSON-RPC check
    req_lines = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
        json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "popper_check_manuscript",
                "arguments": {"text": f"准确率 [[claim:C1]]94.2%[[/claim]]（[[ev:{diag_id}]]）。"},
            },
        }),
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "popper", "mcp", "--mode", "v2", "--root", str(ws),
         "--project", str(project), "--run-dir", str(run_dir)],
        input="\n".join(req_lines) + "\n",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    responses = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
    assert len(responses) == 2
    cli_result = responses[1]["result"]["structuredContent"]
    assert cli_result["passed"] is False
    assert cli_result["status"] == GATE_FAILED
    assert any(p["type"] == "诊断不可替代观察" for p in cli_result["problems"])


def test_bound_manuscript_rejects_diag_as_claim_id_and_numeric_author_note(tmp_path):
    ws = tmp_path / "bound"
    ws.mkdir()
    project, run_dir, _obs_id, diag_id = _seed_study_with_diag(ws)
    evidence_dir = ws / "evidence"
    export_research_evidence(project, run_dir, evidence_dir)
    bundle = read_json(evidence_dir / "research-evidence.json")
    real_claim_id = bundle["bindings"][0]["claim_id"]

    # _validate_input rejects DIAG-* as claim_id
    with pytest.raises(ProtocolError, match="未验证的 Claim"):
        _validate_input(
            {
                "schema_version": "1.0",
                "title": "草稿",
                "sections": [{"heading": "结果", "blocks": [{"kind": "claim", "claim_id": diag_id}]}],
            },
            {real_claim_id: {}},
        )

    # materialize_bound_draft rejects DIAG-* paired with numeric claims or [[ markers in author_note
    for bad_note in (
        f"误差归因 {diag_id} 显示准确率提升 15.2%。",
        f"诊断说明 [[ev:{diag_id}]] 支撑结果。",
    ):
        ms_json = ws / "draft.json"
        write_json(
            ms_json,
            {
                "schema_version": "1.0",
                "title": "边界测试草稿",
                "sections": [{
                    "heading": "结果",
                    "blocks": [
                        {"kind": "claim", "claim_id": real_claim_id},
                        {"kind": "author_note", "text": bad_note},
                    ],
                }],
            },
        )
        with pytest.raises(ProtocolError, match="作者说明"):
            materialize_bound_draft(project, run_dir, evidence_dir, ms_json, ws / "out_bad")

    # Rejects DIAG-* as claim_id via materialize_bound_draft
    ms_diag_claim = ws / "draft_diag_claim.json"
    write_json(
        ms_diag_claim,
        {
            "schema_version": "1.0",
            "title": "边界测试草稿",
            "sections": [{
                "heading": "结果",
                "blocks": [
                    {"kind": "claim", "claim_id": real_claim_id},
                    {"kind": "claim", "claim_id": diag_id},
                ],
            }],
        },
    )
    with pytest.raises(ProtocolError, match="未验证的 Claim"):
        materialize_bound_draft(project, run_dir, evidence_dir, ms_diag_claim, ws / "out_diag_claim")


def test_chat_and_workspace_evidence_ids_contract_unchanged(tmp_path):
    ws = tmp_path / "chat"
    ws.mkdir()
    project, run_dir, obs_id, diag_id = _seed_study_with_diag(ws)

    # workspace_evidence_ids still returns (observations, citable) 2-tuple without DIAG-*
    observations, citable = workspace_evidence_ids([run_dir], [project])
    assert obs_id in observations
    assert diag_id not in observations
    assert diag_id not in citable

    # chat.gate_numeric_claims still refuses numeric claims citing only DIAG-* (not in observation_ids)
    text = f"开发集 MAE 是 0.12，见 {diag_id}。"
    gated = gate_numeric_claims(text, observation_ids=observations, literature_ids=citable)
    assert "0.12" not in gated
    assert NUMERIC_CLAIM_REFUSAL in gated
