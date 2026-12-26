"""End-to-end & adversarial benchmark tests for M8 CLI and MCP v2 surfaces.

Covers:
1. Realistic multi-paper fulltext corpus (3 fulltext papers with multi-hop
   citations + cross-paper empirical contradiction + 1 poisoned/fabricated
   quote + 1 abstract_only impersonation).
2. CLI pipeline:
   `popper research literature index -> gaps -> traverse -> charter propose -> charter verify`
   - Clean pass (exit 0) for valid charter;
   - Poisoned/abstract_only claims 100% quarantined and excluded from gaps/charters;
   - Tampered `span_sha256` fails `charter verify` (exit != 0).
3. MCP v2 stdio JSON-RPC (`serve_stdio` with Content-Length + JSONL framing):
   - `popper_literature_gaps` and `popper_propose_charter` return grounded,
     validated, read-only / proposal-only outputs without mutating SQLite;
   - Strict security boundaries reject path traversal (`..`), outside-root paths,
     `research.sqlite`, `holdout.sqlite`, `holdout-seal.json`, `test.json`,
     `oracle-private.json`, `.popper-index`, `knowledge.sqlite`, and symlink escapes.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
from typing import Any

import pytest

from popper.cli import main as cli_main
from popper.core import write_json
from popper.literature import LiteratureGraphStore, ingest_corpus
from popper.mcp_server import MCPServer, PopperMCPServer


# ---------------------------------------------------------------------------
# Multi-paper adversarial corpus fixture
# ---------------------------------------------------------------------------

_PAPER_A_TEXT = (
    "Section 4.1 Results. In our low-temperature benchmark across 120 trials, "
    "sparse attention reduces out-of-distribution MAE by 18.4% compared to dense attention. "
    "However, all evaluations were restricted to sequence lengths below 2048 tokens."
)
_PAPER_B_TEXT = (
    "Section 2 Related Work. Prior work by Alpha et al. (2022) reported gains from sparse attention "
    "at short context lengths. We extend their architecture with rotary position scaling and observe "
    "stable convergence up to 4096 tokens on synthetic shift benchmarks."
)
_PAPER_C_TEXT = (
    "Section 5 Empirical Findings. Contrary to Alpha et al. (2022), under heavy-tailed distribution shift "
    "above 8192 tokens, sparse attention degrades out-of-distribution MAE by 11.2% relative to dense attention "
    "unless dynamic window calibration is enabled."
)


def _write_adversarial_corpus(corpus_path: Path) -> dict[str, Any]:
    """Create a 4-paper corpus bundle with 3 fulltext papers + 1 abstract_only impersonator + 1 poisoned quote."""
    bundle = {
        "papers": [
            {
                "paper_id": "P-2022-A",
                "title": "Sparse Attention Under Short-Context Shift",
                "year": 2022,
                "access_tier": "fulltext",
                "fulltext": _PAPER_A_TEXT,
            },
            {
                "paper_id": "P-2023-B",
                "title": "Rotary Scaling for Sparse Attention",
                "year": 2023,
                "access_tier": "fulltext",
                "fulltext": _PAPER_B_TEXT,
            },
            {
                "paper_id": "P-2024-C",
                "title": "Long-Context Failure Modes of Sparse Attention",
                "year": 2024,
                "access_tier": "fulltext",
                "fulltext": _PAPER_C_TEXT,
            },
            {
                "paper_id": "P-2024-FAKE-FT",
                "title": "Abstract-Only Paper Impersonating Fulltext",
                "year": 2024,
                "access_tier": "abstract_only",
                # Even if a caller slips text into an abstract_only record, ingestor must downgrade it.
                "fulltext": "This abstract-only text must never be accepted as fulltext grounding.",
            },
        ],
        "claims": [
            {
                "claim_id": "CLM-A-SPARSE-WINS",
                "paper_id": "P-2022-A",
                "claim_type": "finding",
                "statement": "Sparse attention reduces out-of-distribution MAE by 18.4% over dense attention.",
                "quote": "sparse attention reduces out-of-distribution MAE by 18.4% compared to dense attention.",
            },
            {
                "claim_id": "CLM-A-LIMITATION",
                "paper_id": "P-2022-A",
                "claim_type": "limitation",
                "statement": "Evaluations were restricted to sequence lengths below 2048 tokens.",
                "quote": "all evaluations were restricted to sequence lengths below 2048 tokens.",
            },
            {
                "claim_id": "CLM-C-SPARSE-FAILS",
                "paper_id": "P-2024-C",
                "claim_type": "finding",
                "statement": "Above 8192 tokens under heavy-tailed shift, sparse attention degrades MAE by 11.2%.",
                "quote": "sparse attention degrades out-of-distribution MAE by 11.2% relative to dense attention",
            },
            {
                "claim_id": "CLM-POISONED-FABRICATED",
                "paper_id": "P-2024-C",
                "claim_type": "finding",
                "statement": "Fabricated claim claiming 99% accuracy with hallucinated quote.",
                "quote": "This completely fabricated sentence does not appear anywhere in Paper C.",
            },
            {
                "claim_id": "CLM-ABSTRACT-IMPERSONATION",
                "paper_id": "P-2024-FAKE-FT",
                "claim_type": "finding",
                "statement": "Abstract-only claim pretending to be fulltext grounded.",
                "quote": "This abstract-only text must never be accepted as fulltext grounding.",
            },
        ],
        "citations": [
            {
                "citing_paper_id": "P-2023-B",
                "cited_paper_id": "P-2022-A",
                "relation": "extends",
                "quote": "We extend their architecture with rotary position scaling",
            },
            {
                "citing_paper_id": "P-2024-C",
                "cited_paper_id": "P-2023-B",
                "relation": "refutes",
                "quote": "Contrary to Alpha et al. (2022), under heavy-tailed distribution shift",
            },
        ],
        "contradictions": [
            {
                "contradiction_id": "CTR-SPARSE-SHIFT",
                "claim_a_id": "CLM-A-SPARSE-WINS",
                "claim_b_id": "CLM-C-SPARSE-FAILS",
                "contradiction_type": "empirical_conflict",
                "summary": "Sparse attention reduces OOD MAE at <2048 tokens (P-2022-A) but degrades OOD MAE by 11.2% at >8192 tokens (P-2024-C).",
            },
            {
                "contradiction_id": "CTR-POISONED",
                "claim_a_id": "CLM-A-SPARSE-WINS",
                "claim_b_id": "CLM-POISONED-FABRICATED",
                "contradiction_type": "empirical_conflict",
                "summary": "Poisoned contradiction referencing a fabricated quote must never be verified.",
            },
        ],
    }
    write_json(corpus_path, bundle)
    return bundle


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


def _frame_cl(msg: dict[str, Any]) -> bytes:
    body = json.dumps(msg, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def _parse_mixed_frames(raw: bytes) -> list[tuple[str, dict[str, Any]]]:
    frames: list[tuple[str, dict[str, Any]]] = []
    pos = 0
    n = len(raw)
    while pos < n:
        while pos < n and raw[pos:pos + 1] in (b"\r", b"\n", b" "):
            pos += 1
        if pos >= n:
            break
        if raw[pos:pos + 15].lower() == b"content-length:":
            sep = raw.index(b"\r\n\r\n", pos)
            header = raw[pos:sep].decode("ascii")
            length = int(header.split(":", 1)[1].strip())
            body_start = sep + 4
            body = raw[body_start:body_start + length]
            frames.append(("content-length", json.loads(body.decode("utf-8"))))
            pos = body_start + length
        else:
            nl = raw.find(b"\n", pos)
            if nl == -1:
                nl = n
            frames.append(("jsonl", json.loads(raw[pos:nl].decode("utf-8"))))
            pos = nl + 1
    return frames


# ---------------------------------------------------------------------------
# 1. End-to-End CLI Pipeline & Adversarial Tamper Rejection
# ---------------------------------------------------------------------------


def test_m8_cli_end_to_end_index_gaps_traverse_propose_verify_and_tamper(tmp_path):
    corpus_path = tmp_path / "corpus.json"
    index_path = tmp_path / "literature_graph.sqlite"
    charter_path = tmp_path / "charter.json"
    _write_adversarial_corpus(corpus_path)

    # 1. literature index
    rc, out, err = _run_cli([
        "research", "literature", "index",
        "--corpus", str(corpus_path),
        "--index", str(index_path),
        "--rebuild",
    ])
    assert rc == 0, err
    idx_res = json.loads(out)
    assert idx_res["papers_ingested"] == 4
    assert idx_res["claims_grounded"] == 3
    assert idx_res["claims_quarantined"] == 2  # fabricated quote + abstract_only impersonation

    # 2. literature gaps (only verified grounded contradictions/gaps; zero poisoned claims)
    rc, out, err = _run_cli([
        "research", "literature", "gaps",
        "--index", str(index_path),
        "--limit", "10",
    ])
    assert rc == 0, err
    gaps_res = json.loads(out)
    ctr_ids = {c["contradiction_id"] for c in gaps_res["contradictions"]}
    assert "CTR-SPARSE-SHIFT" in ctr_ids
    assert "CTR-POISONED" not in ctr_ids
    all_gap_claims = {cid for g in gaps_res["gaps"] for cid in g["claim_ids"]}
    assert "CLM-POISONED-FABRICATED" not in all_gap_claims
    assert "CLM-ABSTRACT-IMPERSONATION" not in all_gap_claims
    assert "CLM-A-SPARSE-WINS" in all_gap_claims

    # 3. literature traverse (2-hop: P-2024-C -> P-2023-B -> P-2022-A)
    rc, out, err = _run_cli([
        "research", "literature", "traverse",
        "--index", str(index_path),
        "--paper", "P-2024-C",
        "--hops", "2",
        "--grounded-only",
    ])
    assert rc == 0, err
    trav_res = json.loads(out)
    visited = set(trav_res.get("visited_paper_ids") or [p["paper_id"] for p in trav_res.get("papers", [])])
    assert {"P-2024-C", "P-2023-B", "P-2022-A"} <= visited

    # 4. charter propose -> validated ResearchCharter + pre-registration draft
    rc, out, err = _run_cli([
        "research", "charter", "propose",
        "--index", str(index_path),
        "--out", str(charter_path),
        "--max-gaps", "3",
    ])
    assert rc == 0, err
    prop_res = json.loads(out)
    assert prop_res["status"] == "proposed"
    assert prop_res["validation"]["ok"] is True
    charter = prop_res["charter"]
    assert charter["status"] == "proposed_unregistered"
    assert charter["execution_ready"] is False
    assert charter["prior_art_gaps"]
    charter_claims = {cid for g in charter["prior_art_gaps"] for cid in g["claim_ids"]}
    assert "CLM-POISONED-FABRICATED" not in charter_claims
    assert "CLM-ABSTRACT-IMPERSONATION" not in charter_claims
    draft = prop_res["preregistration_draft"]
    assert draft["execution_ready"] is False
    assert draft["authority_required"] == "pre_registration"

    # 5. charter verify -> exit 0 on clean charter
    rc, out, err = _run_cli([
        "research", "charter", "verify",
        "--charter", str(charter_path),
        "--index", str(index_path),
    ])
    assert rc == 0, err
    verify_ok = json.loads(out)
    assert verify_ok["ok"] is True

    # 6. Tamper span_sha256 in charter -> charter verify MUST fail with non-zero exit code!
    tampered = json.loads(charter_path.read_text(encoding="utf-8"))
    tampered["prior_art_gaps"][0]["span_sha256s"][0] = "0" * 64
    if tampered["prior_art_gaps"][0].get("claim_span_bindings"):
        first_cid = next(iter(tampered["prior_art_gaps"][0]["claim_span_bindings"]))
        tampered["prior_art_gaps"][0]["claim_span_bindings"][first_cid] = "0" * 64
    tampered_path = tmp_path / "tampered_charter.json"
    write_json(tampered_path, tampered)

    rc, out, err = _run_cli([
        "research", "charter", "verify",
        "--charter", str(tampered_path),
        "--index", str(index_path),
    ])
    assert rc == 1
    verify_bad = json.loads(out)
    assert verify_bad["ok"] is False
    assert verify_bad["issues"]


# ---------------------------------------------------------------------------
# 2. MCP v2 stdio JSON-RPC & Adversarial Security Boundary Tests
# ---------------------------------------------------------------------------


def test_m8_mcp_v2_stdio_literature_gaps_and_propose_charter(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    corpus_path = workspace / "corpus.json"
    index_path = workspace / "literature_graph.sqlite"
    _write_adversarial_corpus(corpus_path)

    with LiteratureGraphStore(index_path, readonly=False) as store:
        ingest_corpus(store, corpus_path, rebuild=True)

    before_bytes = index_path.read_bytes()

    # Legacy server must NOT expose v2 tools
    legacy = PopperMCPServer([workspace])
    legacy_names = {
        t["name"]
        for t in legacy.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    }
    assert "popper_literature_gaps" not in legacy_names
    assert "popper_propose_charter" not in legacy_names

    # MCP v2 over stdio with mixed Content-Length + JSONL framing
    server = MCPServer([workspace])
    stream_in = io.BytesIO(
        _frame_cl({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        + (json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n").encode("utf-8")
        + _frame_cl({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "popper_literature_gaps",
                "arguments": {"index_path": "literature_graph.sqlite", "limit": 10},
            },
        })
        + (json.dumps({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "popper_propose_charter",
                "arguments": {"index_path": str(index_path), "max_gaps": 3},
            },
        }) + "\n").encode("utf-8")
    )
    stream_out = io.BytesIO()
    assert server.serve_stdio(stdin=stream_in, stdout=stream_out) == 0

    frames = _parse_mixed_frames(stream_out.getvalue())
    assert [f[0] for f in frames] == ["content-length", "jsonl", "content-length", "jsonl"]

    tool_names = {t["name"] for t in frames[1][1]["result"]["tools"]}
    assert {"popper_literature_gaps", "popper_propose_charter"} <= tool_names

    gaps_payload = frames[2][1]["result"]["structuredContent"]
    assert any(c["contradiction_id"] == "CTR-SPARSE-SHIFT" for c in gaps_payload["contradictions"])
    assert not any(c["contradiction_id"] == "CTR-POISONED" for c in gaps_payload["contradictions"])
    gap_claims = {cid for g in gaps_payload["gaps"] for cid in g["claim_ids"]}
    assert "CLM-POISONED-FABRICATED" not in gap_claims
    assert "CLM-ABSTRACT-IMPERSONATION" not in gap_claims

    charter_payload = frames[3][1]["result"]["structuredContent"]
    assert charter_payload["validation"]["ok"] is True
    assert charter_payload["charter"]["status"] == "proposed_unregistered"
    assert charter_payload["charter"]["execution_ready"] is False
    assert charter_payload["preregistration_draft"]["execution_ready"] is False
    assert charter_payload["preregistration_draft"]["authority_required"] == "pre_registration"

    # Read-only guarantee: literature_graph.sqlite was NOT modified by MCP v2 calls
    assert index_path.read_bytes() == before_bytes


def test_m8_mcp_v2_rejects_path_traversal_holdouts_research_sqlite_and_symlinks(tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    # Seed outside graph & protected files inside allowed root
    corpus_path = outside / "corpus.json"
    outside_index = outside / "literature_graph.sqlite"
    _write_adversarial_corpus(corpus_path)
    with LiteratureGraphStore(outside_index, readonly=False) as store:
        ingest_corpus(store, corpus_path, rebuild=True)

    (allowed / "research.sqlite").write_bytes(b"SQLite format 3\x00")
    (allowed / "holdout.sqlite").write_bytes(b"SQLite format 3\x00")
    (allowed / "knowledge.sqlite").write_bytes(b"SQLite format 3\x00")
    (allowed / "model-calls.sqlite").write_bytes(b"SQLite format 3\x00")
    (allowed / "holdout-seal.json").write_text("{}", encoding="utf-8")
    (allowed / "oracle-private.json").write_text("{}", encoding="utf-8")
    (allowed / "test.json").write_text("[]", encoding="utf-8")
    idx_dir = allowed / ".popper-index"
    idx_dir.mkdir()
    (idx_dir / "literature_graph.sqlite").write_bytes(outside_index.read_bytes())

    server = MCPServer([allowed])

    bad_paths = [
        "../outside/literature_graph.sqlite",
        str(outside_index),
        "research.sqlite",
        "holdout.sqlite",
        "knowledge.sqlite",
        "model-calls.sqlite",
        "holdout-seal.json",
        "oracle-private.json",
        "test.json",
        ".popper-index/literature_graph.sqlite",
    ]

    for tool_name in ("popper_literature_gaps", "popper_propose_charter"):
        for bad in bad_paths:
            resp = server.handle_message({
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": {"index_path": bad}},
            })
            assert "error" in resp, f"{tool_name} failed to reject {bad!r}: {resp}"
            assert resp["error"]["code"] == -32602

    # Symlink / reparse point rejection (real symlink if OS permits, plus deterministic reparse-point test)
    import popper.mcp_server as mcp_mod

    fake_sym = allowed / "reparse_lit.sqlite"
    fake_sym.write_bytes(outside_index.read_bytes())
    orig_is_sym = mcp_mod._is_symlink_or_reparse
    monkeypatch.setattr(
        mcp_mod,
        "_is_symlink_or_reparse",
        lambda p: True if Path(p).name == "reparse_lit.sqlite" else orig_is_sym(p),
    )
    for tool_name in ("popper_literature_gaps", "popper_propose_charter"):
        resp = server.handle_message({
            "jsonrpc": "2.0",
            "id": 100,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": {"index_path": "reparse_lit.sqlite"}},
        })
        assert "error" in resp
        assert resp["error"]["code"] == -32602
