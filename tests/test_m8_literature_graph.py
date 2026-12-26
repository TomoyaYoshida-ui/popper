"""Unit & adversarial tests for M8-1 Evidence-Grounded Literature Citation & Contradiction Graph."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from popper.core import ProtocolError, write_json
from popper.literature import (
    CitationEdge,
    ClaimNode,
    ContradictionEdge,
    LiteratureGraphStore,
    PaperNode,
    ingest_corpus,
    ingest_corpus_bundle,
    ingest_scoop_directory,
    normalize_text,
    sha256_text,
    verify_span_grounding,
)


PAPER_A_TEXT = (
    "In our empirical evaluation on shifted quadratic benchmarks, Method Alpha achieves "
    "a 42% MAE reduction over linear baselines when polynomial interactions are included. "
    "However, Method Alpha was only evaluated on low-dimensional synthetic datasets and "
    "has not been tested under heavy-tailed measurement noise."
)

PAPER_B_TEXT = (
    "Extending prior quadratic studies (Paper A), we evaluate Method Alpha under heavy-tailed "
    "noise and find that Method Alpha degrades by 35% MAE relative to robust Huber regression. "
    "Our experiments directly refute the claim that Method Alpha dominates linear baselines "
    "across shifted regimes."
)

PAPER_C_TEXT = (
    "Following Paper A and Paper B, we benchmark regularized spline models across three "
    "transport regimes and confirm that Paper A's quadratic formulation improves low-noise "
    "extrapolation while Paper B's noise sensitivity remains unresolved."
)


# ---------------------------------------------------------------------------
# 1. Cryptographic Span Grounding
# ---------------------------------------------------------------------------


def test_span_grounding_exact_match_and_crlf_normalization():
    quote = "Method Alpha achieves\r\n  a 42% MAE reduction over linear baselines"
    res = verify_span_grounding(PAPER_A_TEXT, quote)
    assert res.grounded is True
    assert res.rejection_reason is None
    assert res.char_start is not None and res.char_end is not None
    assert normalize_text(PAPER_A_TEXT)[res.char_start:res.char_end] == res.normalized_quote
    assert res.span_sha256 == sha256_text(res.normalized_quote)

    # Re-verifying with exact expected_sha256 and offsets passes
    res2 = verify_span_grounding(
        PAPER_A_TEXT,
        quote,
        expected_sha256=res.span_sha256,
        char_start=res.char_start,
        char_end=res.char_end,
    )
    assert res2.grounded is True
    assert res2 == res


def test_span_grounding_rejects_fabrication_tamper_offsets_and_abstract_only():
    valid_quote = "Method Alpha achieves a 42% MAE reduction over linear baselines"
    good = verify_span_grounding(PAPER_A_TEXT, valid_quote)
    assert good.grounded is True

    # 1. Fabricated quote
    fab = verify_span_grounding(PAPER_A_TEXT, "Method Alpha achieves a 99% MAE reduction on ImageNet")
    assert fab.grounded is False
    assert fab.rejection_reason == "quote_not_found_in_fulltext"

    # 2. Mismatched SHA-256
    bad_sha = verify_span_grounding(PAPER_A_TEXT, valid_quote, expected_sha256="0" * 64)
    assert bad_sha.grounded is False
    assert bad_sha.rejection_reason == "span_sha256_mismatch"

    # 3. Out-of-bounds offsets
    oob = verify_span_grounding(PAPER_A_TEXT, valid_quote, char_start=0, char_end=99999)
    assert oob.grounded is False
    assert oob.rejection_reason == "offset_out_of_bounds"

    # 4. Wrong slice at offsets
    wrong_off = verify_span_grounding(
        PAPER_A_TEXT,
        valid_quote,
        char_start=0,
        char_end=len(good.normalized_quote),
    )
    assert wrong_off.grounded is False
    assert wrong_off.rejection_reason == "offset_text_mismatch"

    # 5. abstract_only paper claiming fulltext grounding
    abs_only = verify_span_grounding(PAPER_A_TEXT, valid_quote, access_tier="abstract_only")
    assert abs_only.grounded is False
    assert abs_only.rejection_reason == "abstract_only_cannot_ground_fulltext"

    # 6. Empty / too short quote
    short = verify_span_grounding(PAPER_A_TEXT, "Method")
    assert short.grounded is False
    assert short.rejection_reason == "empty_or_short_quote"


# ---------------------------------------------------------------------------
# 2. Corpus Ingestion, Quarantine, Contradictions, Traversal & Gaps
# ---------------------------------------------------------------------------


def _sample_bundle() -> dict:
    return {
        "papers": [
            {
                "paper_id": "P-A",
                "title": "Quadratic Extrapolation with Method Alpha",
                "year": 2024,
                "doi": "10.1000/alpha.2024",
                "access_tier": "fulltext",
                "fulltext": PAPER_A_TEXT,
            },
            {
                "paper_id": "P-B",
                "title": "Noise Sensitivity of Method Alpha",
                "year": 2025,
                "arxiv_id": "2501.00002",
                "access_tier": "fulltext",
                "fulltext": PAPER_B_TEXT,
            },
            {
                "paper_id": "P-C",
                "title": "Spline Benchmarks Across Transport Regimes",
                "year": 2026,
                "access_tier": "fulltext",
                "fulltext": PAPER_C_TEXT,
            },
            {
                "paper_id": "P-ABS",
                "title": "Abstract-Only Survey Paper",
                "year": 2025,
                "access_tier": "abstract_only",
            },
        ],
        "claims": [
            {
                "claim_id": "CLM-A-FIND",
                "paper_id": "P-A",
                "claim_type": "finding",
                "statement": "Method Alpha achieves a 42% MAE reduction over linear baselines on shifted quadratic tasks.",
                "quote": "Method Alpha achieves a 42% MAE reduction over linear baselines when polynomial interactions are included.",
            },
            {
                "claim_id": "CLM-A-LIM",
                "paper_id": "P-A",
                "claim_type": "limitation",
                "statement": "Method Alpha was not tested under heavy-tailed measurement noise.",
                "quote": "Method Alpha was only evaluated on low-dimensional synthetic datasets and has not been tested under heavy-tailed measurement noise.",
            },
            {
                "claim_id": "CLM-B-REFUTE",
                "paper_id": "P-B",
                "claim_type": "finding",
                "statement": "Method Alpha degrades by 35% MAE under heavy-tailed noise compared to Huber regression.",
                "quote": "Method Alpha degrades by 35% MAE relative to robust Huber regression.",
            },
            {
                "claim_id": "CLM-C-LIM",
                "paper_id": "P-C",
                "claim_type": "limitation",
                "statement": "Paper B's noise sensitivity remains unresolved in transport regimes.",
                "quote": "Paper B's noise sensitivity remains unresolved.",
            },
            {
                "claim_id": "CLM-POISON-FAB",
                "paper_id": "P-A",
                "claim_type": "finding",
                "statement": "Fabricated claim with nonexistent quote.",
                "quote": "This sentence does not appear anywhere in Paper A fulltext.",
            },
            {
                "claim_id": "CLM-POISON-ABS",
                "paper_id": "P-ABS",
                "claim_type": "finding",
                "statement": "Abstract-only paper trying to claim fulltext grounding.",
                "quote": "Some abstract-only quote claiming fulltext verification.",
            },
        ],
        "citations": [
            {
                "citing_paper_id": "P-B",
                "cited_paper_id": "P-A",
                "relation": "refutes",
                "quote": "Our experiments directly refute the claim that Method Alpha dominates linear baselines across shifted regimes.",
            },
            {
                "citing_paper_id": "P-C",
                "cited_paper_id": "P-B",
                "relation": "extends",
                "quote": "Following Paper A and Paper B, we benchmark regularized spline models across three transport regimes",
            },
            {
                "citing_paper_id": "P-C",
                "cited_paper_id": "P-A",
                "relation": "supports",
                "quote": "confirm that Paper A's quadratic formulation improves low-noise extrapolation",
            },
            {
                "citing_paper_id": "P-B",
                "cited_paper_id": "P-A",
                "relation": "mentions",
                "quote": "Fabricated citation quote not in Paper B.",
            },
        ],
        "contradictions": [
            {
                "contradiction_id": "CTR-REAL",
                "claim_a_id": "CLM-A-FIND",
                "claim_b_id": "CLM-B-REFUTE",
                "contradiction_type": "empirical_conflict",
                "summary": "Method Alpha improves MAE by 42% in low-noise quadratic settings (P-A) but degrades by 35% under heavy-tailed noise (P-B).",
            },
            {
                "contradiction_id": "CTR-POISONED",
                "claim_a_id": "CLM-A-FIND",
                "claim_b_id": "CLM-POISON-FAB",
                "contradiction_type": "empirical_conflict",
                "summary": "Poisoned contradiction referencing a fabricated claim.",
            },
        ],
    }


def test_graph_store_ingest_quarantine_traversal_gaps_and_readonly(tmp_path):
    db_path = tmp_path / ".popper-index" / "literature_graph.sqlite"
    with LiteratureGraphStore(db_path) as store:
        summary = ingest_corpus_bundle(store, _sample_bundle(), rebuild=True)
        assert summary["papers_ingested"] == 4
        assert summary["claims_grounded"] == 4
        assert summary["claims_quarantined"] == 2
        assert summary["citations_grounded"] == 3
        assert summary["citations_quarantined"] == 1
        assert summary["contradictions_verified"] == 1
        assert summary["contradictions_unverified"] == 1

        # Quarantined claims carry explicit rejection reasons and fail verify_claim_reference
        fab = store.get_claim("CLM-POISON-FAB")
        assert fab is not None and fab.grounded is False
        assert fab.rejection_reason == "quote_not_found_in_fulltext"
        assert store.verify_claim_reference("CLM-POISON-FAB")["ok"] is False

        abs_claim = store.get_claim("CLM-POISON-ABS")
        assert abs_claim is not None and abs_claim.grounded is False
        assert abs_claim.rejection_reason == "abstract_only_cannot_ground_fulltext"
        assert store.verify_claim_reference("CLM-POISON-ABS")["ok"] is False

        # Grounded claim passes verify_claim_reference and rejects tampered SHA-256
        real_claim = store.get_claim("CLM-A-FIND")
        assert real_claim is not None and real_claim.grounded is True
        assert real_claim.ft_id is not None and real_claim.ft_id.startswith("FT-")
        assert store.verify_claim_reference("CLM-A-FIND", real_claim.span_sha256)["ok"] is True
        assert store.verify_claim_reference("CLM-A-FIND", "f" * 64)["reason"] == "span_sha256_mismatch"

        # Contradiction discovery: verified_only=True excludes poisoned contradiction
        verified_ctrs = store.find_contradictions(verified_only=True)
        assert [c["contradiction_id"] for c in verified_ctrs] == ["CTR-REAL"]
        all_ctrs = store.find_contradictions(verified_only=False)
        assert len(all_ctrs) == 2
        assert store.verify_contradiction_reference("CTR-REAL")["ok"] is True
        assert store.verify_contradiction_reference("CTR-POISONED")["ok"] is False

        # Topic filter works
        assert len(store.find_contradictions(topic="heavy-tailed", verified_only=True)) == 1
        assert len(store.find_contradictions(topic="quantum_gravity", verified_only=True)) == 0

        # Multi-hop citation traversal (grounded_only=True)
        hop1 = store.traverse_citations("P-C", max_hops=1, grounded_only=True)
        assert hop1["hops_by_paper_id"] == {"P-A": 1, "P-B": 1, "P-C": 0}
        assert len(hop1["edges"]) == 2
        hop2 = store.traverse_citations("P-C", max_hops=2, grounded_only=True)
        assert len(hop2["edges"]) == 3

        # Knowledge gaps surface verified contradiction + unchallenged limitation (P-C has no incoming extends/refutes)
        gaps = store.find_knowledge_gaps(limit=10)
        assert len(gaps) >= 2
        assert gaps[0].gap_kind == "unresolved_contradiction"
        assert gaps[0].contradiction_id == "CTR-REAL"
        assert set(gaps[0].claim_ids) == {"CLM-A-FIND", "CLM-B-REFUTE"}
        assert len(gaps[0].span_sha256s) == 2
        assert any(g.gap_kind == "unchallenged_limitation" and "CLM-C-LIM" in g.claim_ids for g in gaps)
        # No quarantined claim can ever appear in knowledge gaps
        for g in gaps:
            assert "CLM-POISON-FAB" not in g.claim_ids
            assert "CLM-POISON-ABS" not in g.claim_ids

        # Rebuild idempotency
        before_stats = store.stats()
        before_gaps = [g.to_dict() for g in store.find_knowledge_gaps(limit=10)]
        ingest_corpus_bundle(store, _sample_bundle(), rebuild=True)
        assert store.stats() == before_stats
        assert [g.to_dict() for g in store.find_knowledge_gaps(limit=10)] == before_gaps

    # Read-only mode queries succeed and writes are blocked
    with LiteratureGraphStore(db_path, readonly=True) as ro_store:
        assert ro_store.stats()["claims_grounded"] == 4
        assert len(ro_store.find_knowledge_gaps(limit=5)) >= 2
        with pytest.raises(ProtocolError, match="Read-only"):
            ro_store.upsert_paper(PaperNode(paper_id="P-NEW", title="Blocked"))


def test_scoop_directory_ingestion_and_unified_ingest_corpus(tmp_path):
    scoop_dir = tmp_path / "scoop_run"
    (scoop_dir / "papers").mkdir(parents=True)
    (scoop_dir / "papers" / "S1.txt").write_text(PAPER_A_TEXT, encoding="utf-8")

    write_json(
        scoop_dir / "step2.json",
        {
            "papers": [
                {"paper_id": "S1", "title": "Scoop Fulltext Paper", "year": 2025, "doi": "10.1000/s1"},
                {"paper_id": "S2", "title": "Scoop Abstract Only", "year": 2025},
            ]
        },
    )
    write_json(
        scoop_dir / "step5.json",
        {
            "papers": [
                {
                    "paper_id": "S1",
                    "access": "fulltext",
                    "passages": [
                        "Method Alpha achieves a 42% MAE reduction over linear baselines when polynomial interactions are included.",
                        "Fabricated passage not present in S1.txt at all.",
                    ],
                },
                {
                    "paper_id": "S2",
                    "access": "abstract_only",
                    "passages": [
                        "Abstract-only passage attempting fulltext grounding.",
                    ],
                },
            ]
        },
    )

    db_path = tmp_path / "lit.sqlite"
    with LiteratureGraphStore(db_path) as store:
        res = ingest_corpus(store, scoop_dir, rebuild=True)
        assert res["papers_ingested"] == 2
        assert res["claims_grounded"] == 1
        assert res["claims_quarantined"] == 2
        assert store.get_paper("S1").access_tier == "fulltext"
        assert store.get_paper("S2").access_tier == "abstract_only"

    # Also test JSON file bundle with external fulltext_path via ingest_corpus
    bundle_dir = tmp_path / "bundle_dir"
    (bundle_dir / "texts").mkdir(parents=True)
    (bundle_dir / "texts" / "p1.txt").write_text(PAPER_A_TEXT, encoding="utf-8")
    write_json(
        bundle_dir / "corpus.json",
        {
            "papers": [
                {
                    "paper_id": "P1",
                    "title": "External Fulltext Paper",
                    "access_tier": "fulltext",
                    "fulltext_path": "texts/p1.txt",
                }
            ],
            "claims": [
                {
                    "claim_id": "CLM-EXT",
                    "paper_id": "P1",
                    "claim_type": "finding",
                    "statement": "Method Alpha achieves a 42% MAE reduction.",
                    "quote": "Method Alpha achieves a 42% MAE reduction over linear baselines",
                }
            ],
        },
    )
    with LiteratureGraphStore(tmp_path / "ext.sqlite") as store:
        res2 = ingest_corpus(store, bundle_dir, rebuild=True)
        assert res2["papers_ingested"] == 1
        assert res2["claims_grounded"] == 1
        assert store.verify_claim_reference("CLM-EXT")["ok"] is True


def test_store_enforces_verified_both_grounded_even_if_caller_sets_true(tmp_path):
    with LiteratureGraphStore(tmp_path / "strict.sqlite") as store:
        store.upsert_paper(PaperNode(paper_id="P1", title="P1", access_tier="abstract_only"))
        c1 = store.upsert_claim(
            ClaimNode(
                claim_id="C1",
                paper_id="P1",
                claim_type="finding",
                statement="Claim 1",
                quote="Some quote here for testing",
                char_start=0,
                char_end=27,
                span_sha256=sha256_text("Some quote here for testing"),
                grounded=True,  # must be downgraded because P1 is abstract_only!
            )
        )
        assert c1.grounded is False
        assert c1.rejection_reason == "abstract_only_cannot_ground_fulltext"

        c2 = store.upsert_claim(
            ClaimNode(
                claim_id="C2",
                paper_id="P1",
                claim_type="finding",
                statement="Claim 2",
                grounded=False,
            )
        )
        ctr = store.upsert_contradiction(
            ContradictionEdge(
                contradiction_id="CTR-FORCE",
                claim_a_id="C1",
                claim_b_id="C2",
                contradiction_type="empirical_conflict",
                summary="Attempt to force verified_both_grounded=True",
                verified_both_grounded=True,
            )
        )
        assert ctr.verified_both_grounded is False
        assert store.find_contradictions(verified_only=True) == []
