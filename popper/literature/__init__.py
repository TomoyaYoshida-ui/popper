"""M8 Evidence-Grounded Literature Citation & Contradiction Graph."""
from __future__ import annotations

from .graph_store import LiteratureGraphStore
from .ingestor import ingest_corpus, ingest_corpus_bundle, ingest_scoop_directory
from .schema import (
    ACCESS_TIERS,
    CITATION_RELATIONS,
    CLAIM_TYPES,
    CONTRADICTION_TYPES,
    GAP_KINDS,
    LITERATURE_GRAPH_SCHEMA_VERSION,
    CitationEdge,
    ClaimNode,
    ContradictionEdge,
    KnowledgeGap,
    PaperNode,
    SpanVerificationResult,
    make_claim_id,
    make_contradiction_id,
    make_ft_id,
    make_gap_id,
)
from .span_grounding import (
    MIN_GROUNDED_QUOTE_CHARS,
    normalize_text,
    sha256_text,
    verify_span_grounding,
)

__all__ = [
    "ACCESS_TIERS",
    "CITATION_RELATIONS",
    "CLAIM_TYPES",
    "CONTRADICTION_TYPES",
    "GAP_KINDS",
    "LITERATURE_GRAPH_SCHEMA_VERSION",
    "MIN_GROUNDED_QUOTE_CHARS",
    "CitationEdge",
    "ClaimNode",
    "ContradictionEdge",
    "KnowledgeGap",
    "LiteratureGraphStore",
    "PaperNode",
    "SpanVerificationResult",
    "ingest_corpus",
    "ingest_corpus_bundle",
    "ingest_scoop_directory",
    "make_claim_id",
    "make_contradiction_id",
    "make_ft_id",
    "make_gap_id",
    "normalize_text",
    "sha256_text",
    "verify_span_grounding",
]
