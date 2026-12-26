"""Typed data models and deterministic IDs for M8 literature citation & contradiction graph."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core import digest

LITERATURE_GRAPH_SCHEMA_VERSION = "popper.literature-graph/v1"
ACCESS_TIERS = frozenset({"fulltext", "abstract_only"})
CLAIM_TYPES = frozenset({"finding", "method", "baseline", "dataset", "limitation"})
CITATION_RELATIONS = frozenset({"supports", "refutes", "extends", "mentions"})
CONTRADICTION_TYPES = frozenset({
    "empirical_conflict",
    "scope_mismatch",
    "baseline_gap",
    "untested_regime",
})
GAP_KINDS = frozenset({
    "unresolved_contradiction",
    "unchallenged_limitation",
    "narrow_scope_high_citation",
})


def make_ft_id(paper_id: str, fulltext_sha256: str) -> str:
    return "FT-" + digest({"paper_id": paper_id, "fulltext_sha256": fulltext_sha256})[:16]


def make_claim_id(paper_id: str, claim_type: str, statement: str, span_sha256: str) -> str:
    return "CLM-" + digest({
        "paper_id": paper_id,
        "claim_type": claim_type,
        "statement": statement,
        "span_sha256": span_sha256,
    })[:16]


def make_contradiction_id(claim_a_id: str, claim_b_id: str, contradiction_type: str) -> str:
    a, b = sorted((claim_a_id, claim_b_id))
    return "CTR-" + digest({
        "claim_a_id": a,
        "claim_b_id": b,
        "contradiction_type": contradiction_type,
    })[:16]


def make_gap_id(gap_kind: str, claim_ids: tuple[str, ...], contradiction_id: str | None = None) -> str:
    return "GAP-" + digest({
        "gap_kind": gap_kind,
        "claim_ids": list(sorted(claim_ids)),
        "contradiction_id": contradiction_id,
    })[:16]


@dataclass(frozen=True)
class SpanVerificationResult:
    grounded: bool
    normalized_quote: str
    char_start: int | None
    char_end: int | None
    span_sha256: str
    rejection_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "grounded": self.grounded,
            "normalized_quote": self.normalized_quote,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "span_sha256": self.span_sha256,
            "rejection_reason": self.rejection_reason,
        }


@dataclass(frozen=True)
class PaperNode:
    paper_id: str
    title: str
    year: int | None = None
    doi: str | None = None
    arxiv_id: str | None = None
    access_tier: str = "abstract_only"
    fulltext_sha256: str | None = None
    ft_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "paper_id": self.paper_id,
            "title": self.title,
            "year": self.year,
            "doi": self.doi,
            "arxiv_id": self.arxiv_id,
            "access_tier": self.access_tier,
            "fulltext_sha256": self.fulltext_sha256,
            "ft_id": self.ft_id,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ClaimNode:
    claim_id: str
    paper_id: str
    claim_type: str
    statement: str
    ft_id: str | None = None
    quote: str = ""
    char_start: int | None = None
    char_end: int | None = None
    span_sha256: str = ""
    grounded: bool = False
    rejection_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "paper_id": self.paper_id,
            "claim_type": self.claim_type,
            "statement": self.statement,
            "ft_id": self.ft_id,
            "quote": self.quote,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "span_sha256": self.span_sha256,
            "grounded": self.grounded,
            "rejection_reason": self.rejection_reason,
        }


@dataclass(frozen=True)
class CitationEdge:
    citing_paper_id: str
    cited_paper_id: str
    relation: str
    quote: str = ""
    char_start: int | None = None
    char_end: int | None = None
    span_sha256: str = ""
    grounded: bool = False
    rejection_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "citing_paper_id": self.citing_paper_id,
            "cited_paper_id": self.cited_paper_id,
            "relation": self.relation,
            "quote": self.quote,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "span_sha256": self.span_sha256,
            "grounded": self.grounded,
            "rejection_reason": self.rejection_reason,
        }


@dataclass(frozen=True)
class ContradictionEdge:
    contradiction_id: str
    claim_a_id: str
    claim_b_id: str
    contradiction_type: str
    summary: str
    verified_both_grounded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "contradiction_id": self.contradiction_id,
            "claim_a_id": self.claim_a_id,
            "claim_b_id": self.claim_b_id,
            "contradiction_type": self.contradiction_type,
            "summary": self.summary,
            "verified_both_grounded": self.verified_both_grounded,
        }


@dataclass(frozen=True)
class KnowledgeGap:
    gap_id: str
    gap_kind: str
    summary: str
    claim_ids: tuple[str, ...]
    paper_ids: tuple[str, ...]
    contradiction_id: str | None = None
    ft_ids: tuple[str, ...] = ()
    span_sha256s: tuple[str, ...] = ()
    score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "gap_id": self.gap_id,
            "gap_kind": self.gap_kind,
            "summary": self.summary,
            "claim_ids": list(self.claim_ids),
            "paper_ids": list(self.paper_ids),
            "contradiction_id": self.contradiction_id,
            "ft_ids": list(self.ft_ids),
            "span_sha256s": list(self.span_sha256s),
            "score": self.score,
        }


__all__ = [
    "ACCESS_TIERS",
    "CITATION_RELATIONS",
    "CLAIM_TYPES",
    "CONTRADICTION_TYPES",
    "GAP_KINDS",
    "LITERATURE_GRAPH_SCHEMA_VERSION",
    "CitationEdge",
    "ClaimNode",
    "ContradictionEdge",
    "KnowledgeGap",
    "PaperNode",
    "SpanVerificationResult",
    "make_claim_id",
    "make_contradiction_id",
    "make_ft_id",
    "make_gap_id",
]
