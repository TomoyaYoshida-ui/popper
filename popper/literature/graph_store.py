"""Rebuildable stdlib SQLite sidecar for the M8 literature citation & contradiction graph.

Strictly decoupled from `research.sqlite` and its event hash chain. Supports
read-only (`?mode=ro`) querying and deterministic gap / contradiction discovery.
"""
from __future__ import annotations

from collections import deque
import json
from pathlib import Path
import sqlite3
from typing import Any

from ..core import ProtocolError, canonical
from .schema import (
    ACCESS_TIERS,
    CITATION_RELATIONS,
    CLAIM_TYPES,
    CONTRADICTION_TYPES,
    LITERATURE_GRAPH_SCHEMA_VERSION,
    CitationEdge,
    ClaimNode,
    ContradictionEdge,
    KnowledgeGap,
    PaperNode,
    make_gap_id,
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS papers (
    paper_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    year INTEGER,
    doi TEXT,
    arxiv_id TEXT,
    access_tier TEXT NOT NULL,
    fulltext_sha256 TEXT,
    ft_id TEXT,
    metadata_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS claims (
    claim_id TEXT PRIMARY KEY,
    paper_id TEXT NOT NULL,
    claim_type TEXT NOT NULL,
    statement TEXT NOT NULL,
    ft_id TEXT,
    quote TEXT NOT NULL,
    char_start INTEGER,
    char_end INTEGER,
    span_sha256 TEXT NOT NULL,
    grounded INTEGER NOT NULL,
    rejection_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_claims_paper ON claims(paper_id);
CREATE INDEX IF NOT EXISTS idx_claims_grounded ON claims(grounded, claim_type);

CREATE TABLE IF NOT EXISTS citations (
    citing_paper_id TEXT NOT NULL,
    cited_paper_id TEXT NOT NULL,
    relation TEXT NOT NULL,
    quote TEXT NOT NULL,
    char_start INTEGER,
    char_end INTEGER,
    span_sha256 TEXT NOT NULL,
    grounded INTEGER NOT NULL,
    rejection_reason TEXT,
    PRIMARY KEY (citing_paper_id, cited_paper_id, relation, span_sha256)
);

CREATE INDEX IF NOT EXISTS idx_citations_citing ON citations(citing_paper_id);
CREATE INDEX IF NOT EXISTS idx_citations_cited ON citations(cited_paper_id);

CREATE TABLE IF NOT EXISTS contradictions (
    contradiction_id TEXT PRIMARY KEY,
    claim_a_id TEXT NOT NULL,
    claim_b_id TEXT NOT NULL,
    contradiction_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    verified_both_grounded INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_contradictions_verified ON contradictions(verified_both_grounded);
"""


class LiteratureGraphStore:
    """Rebuildable, read-only-capable SQLite sidecar for grounded literature graphs."""

    def __init__(self, db_path: str | Path, *, readonly: bool = False):
        self.db_path = Path(db_path).resolve()
        self.readonly = bool(readonly)
        if self.readonly:
            if not self.db_path.is_file():
                raise ProtocolError(f"Literature graph index does not exist: {self.db_path.name}")
            uri = self.db_path.as_uri() + "?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True)
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        if not self.readonly:
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                ("schema_version", LITERATURE_GRAPH_SCHEMA_VERSION),
            )
            self._conn.commit()

    def close(self) -> None:
        if getattr(self, "_conn", None) is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "LiteratureGraphStore":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _require_writable(self) -> None:
        if self.readonly:
            raise ProtocolError("Read-only LiteratureGraphStore cannot be modified")

    def clear(self) -> None:
        self._require_writable()
        with self._conn:
            self._conn.execute("DELETE FROM contradictions")
            self._conn.execute("DELETE FROM citations")
            self._conn.execute("DELETE FROM claims")
            self._conn.execute("DELETE FROM papers")

    # ------------------------------------------------------------------
    # Write APIs
    # ------------------------------------------------------------------

    def upsert_paper(self, paper: PaperNode) -> PaperNode:
        self._require_writable()
        if not paper.paper_id or not paper.title:
            raise ProtocolError("PaperNode requires non-empty paper_id and title")
        if paper.access_tier not in ACCESS_TIERS:
            raise ProtocolError(f"Invalid access_tier: {paper.access_tier!r}")
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO papers(
                    paper_id, title, year, doi, arxiv_id, access_tier,
                    fulltext_sha256, ft_id, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    paper.paper_id,
                    paper.title,
                    paper.year,
                    paper.doi,
                    paper.arxiv_id,
                    paper.access_tier,
                    paper.fulltext_sha256,
                    paper.ft_id,
                    canonical(paper.metadata or {}),
                ),
            )
        return paper

    def upsert_claim(self, claim: ClaimNode) -> ClaimNode:
        self._require_writable()
        if not claim.claim_id or not claim.paper_id or not claim.statement:
            raise ProtocolError("ClaimNode requires claim_id, paper_id, and statement")
        if claim.claim_type not in CLAIM_TYPES:
            raise ProtocolError(f"Invalid claim_type: {claim.claim_type!r}")
        # Enforce hard invariant: grounded claim MUST belong to a fulltext paper and have span_sha256
        paper = self.get_paper(claim.paper_id)
        grounded = bool(claim.grounded)
        rejection_reason = claim.rejection_reason
        if grounded:
            if paper is None:
                grounded = False
                rejection_reason = "unknown_paper"
            elif paper.access_tier != "fulltext":
                grounded = False
                rejection_reason = "abstract_only_cannot_ground_fulltext"
            elif not claim.span_sha256 or claim.char_start is None or claim.char_end is None:
                grounded = False
                rejection_reason = "missing_span_binding"
        stored = ClaimNode(
            claim_id=claim.claim_id,
            paper_id=claim.paper_id,
            claim_type=claim.claim_type,
            statement=claim.statement,
            ft_id=claim.ft_id or (paper.ft_id if paper else None),
            quote=claim.quote,
            char_start=claim.char_start if grounded else None,
            char_end=claim.char_end if grounded else None,
            span_sha256=claim.span_sha256,
            grounded=grounded,
            rejection_reason=None if grounded else (rejection_reason or "ungrounded"),
        )
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO claims(
                    claim_id, paper_id, claim_type, statement, ft_id, quote,
                    char_start, char_end, span_sha256, grounded, rejection_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    stored.claim_id,
                    stored.paper_id,
                    stored.claim_type,
                    stored.statement,
                    stored.ft_id,
                    stored.quote,
                    stored.char_start,
                    stored.char_end,
                    stored.span_sha256,
                    1 if stored.grounded else 0,
                    stored.rejection_reason,
                ),
            )
        return stored

    def upsert_citation(self, edge: CitationEdge) -> CitationEdge:
        self._require_writable()
        if not edge.citing_paper_id or not edge.cited_paper_id:
            raise ProtocolError("CitationEdge requires citing_paper_id and cited_paper_id")
        if edge.relation not in CITATION_RELATIONS:
            raise ProtocolError(f"Invalid citation relation: {edge.relation!r}")
        citing = self.get_paper(edge.citing_paper_id)
        grounded = bool(edge.grounded)
        rejection_reason = edge.rejection_reason
        if grounded:
            if citing is None or citing.access_tier != "fulltext":
                grounded = False
                rejection_reason = "abstract_only_cannot_ground_fulltext"
            elif not edge.span_sha256 or edge.char_start is None or edge.char_end is None:
                grounded = False
                rejection_reason = "missing_span_binding"
        stored = CitationEdge(
            citing_paper_id=edge.citing_paper_id,
            cited_paper_id=edge.cited_paper_id,
            relation=edge.relation,
            quote=edge.quote,
            char_start=edge.char_start if grounded else None,
            char_end=edge.char_end if grounded else None,
            span_sha256=edge.span_sha256,
            grounded=grounded,
            rejection_reason=None if grounded else (rejection_reason or "ungrounded"),
        )
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO citations(
                    citing_paper_id, cited_paper_id, relation, quote,
                    char_start, char_end, span_sha256, grounded, rejection_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    stored.citing_paper_id,
                    stored.cited_paper_id,
                    stored.relation,
                    stored.quote,
                    stored.char_start,
                    stored.char_end,
                    stored.span_sha256,
                    1 if stored.grounded else 0,
                    stored.rejection_reason,
                ),
            )
        return stored

    def upsert_contradiction(self, edge: ContradictionEdge) -> ContradictionEdge:
        self._require_writable()
        if not edge.contradiction_id or not edge.claim_a_id or not edge.claim_b_id:
            raise ProtocolError("ContradictionEdge requires contradiction_id, claim_a_id, claim_b_id")
        if edge.contradiction_type not in CONTRADICTION_TYPES:
            raise ProtocolError(f"Invalid contradiction_type: {edge.contradiction_type!r}")
        if edge.claim_a_id == edge.claim_b_id:
            raise ProtocolError("ContradictionEdge cannot link a claim to itself")
        claim_a = self.get_claim(edge.claim_a_id)
        claim_b = self.get_claim(edge.claim_b_id)
        # Hard invariant: verified_both_grounded is ALWAYS computed from stored grounded claims
        verified = bool(
            claim_a is not None
            and claim_b is not None
            and claim_a.grounded
            and claim_b.grounded
        )
        stored = ContradictionEdge(
            contradiction_id=edge.contradiction_id,
            claim_a_id=edge.claim_a_id,
            claim_b_id=edge.claim_b_id,
            contradiction_type=edge.contradiction_type,
            summary=edge.summary,
            verified_both_grounded=verified,
        )
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO contradictions(
                    contradiction_id, claim_a_id, claim_b_id,
                    contradiction_type, summary, verified_both_grounded
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    stored.contradiction_id,
                    stored.claim_a_id,
                    stored.claim_b_id,
                    stored.contradiction_type,
                    stored.summary,
                    1 if stored.verified_both_grounded else 0,
                ),
            )
        return stored

    # ------------------------------------------------------------------
    # Row decoders
    # ------------------------------------------------------------------

    @staticmethod
    def _paper_from_row(row: sqlite3.Row) -> PaperNode:
        return PaperNode(
            paper_id=row["paper_id"],
            title=row["title"],
            year=row["year"],
            doi=row["doi"],
            arxiv_id=row["arxiv_id"],
            access_tier=row["access_tier"],
            fulltext_sha256=row["fulltext_sha256"],
            ft_id=row["ft_id"],
            metadata=json.loads(row["metadata_json"]) if row["metadata_json"] else {},
        )

    @staticmethod
    def _claim_from_row(row: sqlite3.Row) -> ClaimNode:
        return ClaimNode(
            claim_id=row["claim_id"],
            paper_id=row["paper_id"],
            claim_type=row["claim_type"],
            statement=row["statement"],
            ft_id=row["ft_id"],
            quote=row["quote"],
            char_start=row["char_start"],
            char_end=row["char_end"],
            span_sha256=row["span_sha256"],
            grounded=bool(row["grounded"]),
            rejection_reason=row["rejection_reason"],
        )

    @staticmethod
    def _citation_from_row(row: sqlite3.Row) -> CitationEdge:
        return CitationEdge(
            citing_paper_id=row["citing_paper_id"],
            cited_paper_id=row["cited_paper_id"],
            relation=row["relation"],
            quote=row["quote"],
            char_start=row["char_start"],
            char_end=row["char_end"],
            span_sha256=row["span_sha256"],
            grounded=bool(row["grounded"]),
            rejection_reason=row["rejection_reason"],
        )

    @staticmethod
    def _contradiction_from_row(row: sqlite3.Row) -> ContradictionEdge:
        return ContradictionEdge(
            contradiction_id=row["contradiction_id"],
            claim_a_id=row["claim_a_id"],
            claim_b_id=row["claim_b_id"],
            contradiction_type=row["contradiction_type"],
            summary=row["summary"],
            verified_both_grounded=bool(row["verified_both_grounded"]),
        )

    # ------------------------------------------------------------------
    # Query & Verification APIs
    # ------------------------------------------------------------------

    def get_paper(self, paper_id: str) -> PaperNode | None:
        row = self._conn.execute(
            "SELECT * FROM papers WHERE paper_id = ?", (paper_id,)
        ).fetchone()
        return self._paper_from_row(row) if row is not None else None

    def get_claim(self, claim_id: str) -> ClaimNode | None:
        row = self._conn.execute(
            "SELECT * FROM claims WHERE claim_id = ?", (claim_id,)
        ).fetchone()
        return self._claim_from_row(row) if row is not None else None

    def get_contradiction(self, contradiction_id: str) -> ContradictionEdge | None:
        row = self._conn.execute(
            "SELECT * FROM contradictions WHERE contradiction_id = ?", (contradiction_id,)
        ).fetchone()
        return self._contradiction_from_row(row) if row is not None else None

    def list_papers(self, *, access_tier: str | None = None) -> list[PaperNode]:
        if access_tier is not None:
            rows = self._conn.execute(
                "SELECT * FROM papers WHERE access_tier = ? ORDER BY paper_id",
                (access_tier,),
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM papers ORDER BY paper_id").fetchall()
        return [self._paper_from_row(r) for r in rows]

    def list_claims(
        self,
        *,
        paper_id: str | None = None,
        grounded_only: bool = False,
        claim_type: str | None = None,
    ) -> list[ClaimNode]:
        clauses: list[str] = []
        params: list[Any] = []
        if paper_id is not None:
            clauses.append("paper_id = ?")
            params.append(paper_id)
        if grounded_only:
            clauses.append("grounded = 1")
        if claim_type is not None:
            clauses.append("claim_type = ?")
            params.append(claim_type)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM claims{where} ORDER BY claim_id", params
        ).fetchall()
        return [self._claim_from_row(r) for r in rows]

    def list_citations(
        self,
        *,
        paper_id: str | None = None,
        grounded_only: bool = False,
    ) -> list[CitationEdge]:
        clauses: list[str] = []
        params: list[Any] = []
        if paper_id is not None:
            clauses.append("(citing_paper_id = ? OR cited_paper_id = ?)")
            params.extend([paper_id, paper_id])
        if grounded_only:
            clauses.append("grounded = 1")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM citations{where} ORDER BY citing_paper_id, cited_paper_id, relation, span_sha256",
            params,
        ).fetchall()
        return [self._citation_from_row(r) for r in rows]

    def traverse_citations(
        self,
        paper_id: str,
        max_hops: int = 2,
        *,
        grounded_only: bool = False,
    ) -> dict[str, Any]:
        """Deterministic BFS traversal of outgoing & incoming citation edges up to `max_hops`."""
        if max_hops < 0:
            raise ProtocolError("max_hops must be non-negative")
        hops: dict[str, int] = {paper_id: 0}
        queue: deque[tuple[str, int]] = deque([(paper_id, 0)])
        seen_edges: dict[tuple[str, str, str, str], CitationEdge] = {}

        while queue:
            current, depth = queue.popleft()
            if depth >= max_hops:
                continue
            for edge in self.list_citations(paper_id=current, grounded_only=grounded_only):
                key = (edge.citing_paper_id, edge.cited_paper_id, edge.relation, edge.span_sha256)
                seen_edges[key] = edge
                neighbor = edge.cited_paper_id if edge.citing_paper_id == current else edge.citing_paper_id
                if neighbor not in hops:
                    hops[neighbor] = depth + 1
                    queue.append((neighbor, depth + 1))

        papers = []
        for pid in sorted(hops):
            node = self.get_paper(pid)
            if node is not None:
                papers.append(node.to_dict())
        edges = [
            seen_edges[k].to_dict()
            for k in sorted(seen_edges)
        ]
        return {
            "root_paper_id": paper_id,
            "max_hops": max_hops,
            "grounded_only": grounded_only,
            "hops_by_paper_id": dict(sorted(hops.items())),
            "papers": papers,
            "edges": edges,
        }

    def find_contradictions(
        self,
        topic: str | None = None,
        verified_only: bool = True,
    ) -> list[dict[str, Any]]:
        """Return contradictions, optionally filtered by topic substring and grounded verification."""
        if verified_only:
            rows = self._conn.execute(
                "SELECT * FROM contradictions WHERE verified_both_grounded = 1 ORDER BY contradiction_id"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM contradictions ORDER BY contradiction_id"
            ).fetchall()

        topic_needle = topic.casefold().strip() if isinstance(topic, str) and topic.strip() else None
        results: list[dict[str, Any]] = []
        for row in rows:
            edge = self._contradiction_from_row(row)
            claim_a = self.get_claim(edge.claim_a_id)
            claim_b = self.get_claim(edge.claim_b_id)
            if verified_only and not (claim_a and claim_b and claim_a.grounded and claim_b.grounded):
                continue
            if topic_needle is not None:
                haystack = " ".join(
                    part for part in (
                        edge.summary,
                        claim_a.statement if claim_a else "",
                        claim_b.statement if claim_b else "",
                    )
                    if part
                ).casefold()
                if topic_needle not in haystack:
                    continue
            results.append({
                **edge.to_dict(),
                "claim_a": claim_a.to_dict() if claim_a else None,
                "claim_b": claim_b.to_dict() if claim_b else None,
            })
        return results

    def find_knowledge_gaps(
        self,
        limit: int = 10,
        *,
        topic: str | None = None,
    ) -> list[KnowledgeGap]:
        """Surface verified unresolved contradictions, unchallenged limitations, and narrow-scope high-citation claims."""
        if limit <= 0:
            return []
        topic_needle = topic.casefold().strip() if isinstance(topic, str) and topic.strip() else None
        gaps: list[KnowledgeGap] = []
        seen_gap_ids: set[str] = set()

        def _matches_topic(*texts: str) -> bool:
            if topic_needle is None:
                return True
            return topic_needle in " ".join(texts).casefold()

        # 1. Verified unresolved contradictions (highest priority)
        for item in self.find_contradictions(topic=topic, verified_only=True):
            claim_a = item["claim_a"]
            claim_b = item["claim_b"]
            if not claim_a or not claim_b:
                continue
            claim_ids = tuple(sorted({claim_a["claim_id"], claim_b["claim_id"]}))
            paper_ids = tuple(sorted({claim_a["paper_id"], claim_b["paper_id"]}))
            ft_ids = tuple(sorted({
                fid for fid in (claim_a.get("ft_id"), claim_b.get("ft_id")) if isinstance(fid, str) and fid
            }))
            span_shas = tuple(sorted({
                sha for sha in (claim_a.get("span_sha256"), claim_b.get("span_sha256")) if isinstance(sha, str) and sha
            }))
            gap_id = make_gap_id("unresolved_contradiction", claim_ids, item["contradiction_id"])
            if gap_id in seen_gap_ids:
                continue
            seen_gap_ids.add(gap_id)
            gaps.append(KnowledgeGap(
                gap_id=gap_id,
                gap_kind="unresolved_contradiction",
                summary=item["summary"],
                claim_ids=claim_ids,
                paper_ids=paper_ids,
                contradiction_id=item["contradiction_id"],
                ft_ids=ft_ids,
                span_sha256s=span_shas,
                score=1.0,
            ))

        # Build incoming grounded citation counts for gap heuristics 2 & 3
        incoming_by_paper: dict[str, list[CitationEdge]] = {}
        for edge in self.list_citations(grounded_only=True):
            incoming_by_paper.setdefault(edge.cited_paper_id, []).append(edge)

        # 2. Unchallenged grounded limitations (no grounded 'extends' or 'refutes' citation addressing the paper)
        for claim in self.list_claims(grounded_only=True, claim_type="limitation"):
            incoming = incoming_by_paper.get(claim.paper_id, [])
            addressed = any(e.relation in {"extends", "refutes"} for e in incoming)
            if addressed:
                continue
            paper = self.get_paper(claim.paper_id)
            paper_title = paper.title if paper else claim.paper_id
            if not _matches_topic(claim.statement, paper_title):
                continue
            claim_ids = (claim.claim_id,)
            gap_id = make_gap_id("unchallenged_limitation", claim_ids)
            if gap_id in seen_gap_ids:
                continue
            seen_gap_ids.add(gap_id)
            gaps.append(KnowledgeGap(
                gap_id=gap_id,
                gap_kind="unchallenged_limitation",
                summary=f"Unchallenged limitation in {paper_title}: {claim.statement}",
                claim_ids=claim_ids,
                paper_ids=(claim.paper_id,),
                contradiction_id=None,
                ft_ids=(claim.ft_id,) if claim.ft_id else (),
                span_sha256s=(claim.span_sha256,) if claim.span_sha256 else (),
                score=0.75,
            ))

        # 3. High-citation grounded findings with narrow/untested scope (cited >= 2 times with no refutation)
        for claim in self.list_claims(grounded_only=True, claim_type="finding"):
            incoming = incoming_by_paper.get(claim.paper_id, [])
            if len(incoming) < 2:
                continue
            if any(e.relation == "refutes" for e in incoming):
                continue
            paper = self.get_paper(claim.paper_id)
            paper_title = paper.title if paper else claim.paper_id
            if not _matches_topic(claim.statement, paper_title):
                continue
            claim_ids = (claim.claim_id,)
            gap_id = make_gap_id("narrow_scope_high_citation", claim_ids)
            if gap_id in seen_gap_ids:
                continue
            seen_gap_ids.add(gap_id)
            gaps.append(KnowledgeGap(
                gap_id=gap_id,
                gap_kind="narrow_scope_high_citation",
                summary=f"High-citation unrefuted finding ({len(incoming)} citations) in {paper_title}: {claim.statement}",
                claim_ids=claim_ids,
                paper_ids=(claim.paper_id,),
                contradiction_id=None,
                ft_ids=(claim.ft_id,) if claim.ft_id else (),
                span_sha256s=(claim.span_sha256,) if claim.span_sha256 else (),
                score=round(0.5 + min(0.2, 0.05 * len(incoming)), 4),
            ))

        gaps.sort(key=lambda g: (-g.score, g.gap_id))
        return gaps[:limit]

    def verify_claim_reference(
        self,
        claim_id: str,
        expected_span_sha256: str | None = None,
        *,
        expected_ft_id: str | None = None,
    ) -> dict[str, Any]:
        """Verify that `claim_id` exists, is cryptographically grounded, and matches optional SHA-256 / FT-*."""
        claim = self.get_claim(claim_id)
        if claim is None:
            return {"ok": False, "claim_id": claim_id, "reason": "unknown_claim_id", "claim": None}
        if not claim.grounded:
            return {
                "ok": False,
                "claim_id": claim_id,
                "reason": claim.rejection_reason or "claim_not_grounded",
                "claim": claim.to_dict(),
            }
        paper = self.get_paper(claim.paper_id)
        if paper is None or paper.access_tier != "fulltext":
            return {
                "ok": False,
                "claim_id": claim_id,
                "reason": "abstract_only_cannot_ground_fulltext",
                "claim": claim.to_dict(),
            }
        if expected_span_sha256 is not None and claim.span_sha256 != expected_span_sha256:
            return {
                "ok": False,
                "claim_id": claim_id,
                "reason": "span_sha256_mismatch",
                "claim": claim.to_dict(),
            }
        if expected_ft_id is not None and claim.ft_id != expected_ft_id:
            return {
                "ok": False,
                "claim_id": claim_id,
                "reason": "ft_id_mismatch",
                "claim": claim.to_dict(),
            }
        return {"ok": True, "claim_id": claim_id, "reason": None, "claim": claim.to_dict()}

    def verify_contradiction_reference(self, contradiction_id: str) -> dict[str, Any]:
        """Verify that `contradiction_id` exists and BOTH linked claims are grounded."""
        edge = self.get_contradiction(contradiction_id)
        if edge is None:
            return {
                "ok": False,
                "contradiction_id": contradiction_id,
                "reason": "unknown_contradiction_id",
                "contradiction": None,
            }
        check_a = self.verify_claim_reference(edge.claim_a_id)
        check_b = self.verify_claim_reference(edge.claim_b_id)
        if not edge.verified_both_grounded or not check_a["ok"] or not check_b["ok"]:
            return {
                "ok": False,
                "contradiction_id": contradiction_id,
                "reason": "contradiction_not_both_grounded",
                "contradiction": edge.to_dict(),
            }
        return {
            "ok": True,
            "contradiction_id": contradiction_id,
            "reason": None,
            "contradiction": edge.to_dict(),
        }

    def stats(self) -> dict[str, int]:
        def _count(sql: str) -> int:
            return int(self._conn.execute(sql).fetchone()[0])

        return {
            "papers_total": _count("SELECT COUNT(*) FROM papers"),
            "papers_fulltext": _count("SELECT COUNT(*) FROM papers WHERE access_tier = 'fulltext'"),
            "claims_total": _count("SELECT COUNT(*) FROM claims"),
            "claims_grounded": _count("SELECT COUNT(*) FROM claims WHERE grounded = 1"),
            "claims_quarantined": _count("SELECT COUNT(*) FROM claims WHERE grounded = 0"),
            "citations_total": _count("SELECT COUNT(*) FROM citations"),
            "citations_grounded": _count("SELECT COUNT(*) FROM citations WHERE grounded = 1"),
            "citations_quarantined": _count("SELECT COUNT(*) FROM citations WHERE grounded = 0"),
            "contradictions_total": _count("SELECT COUNT(*) FROM contradictions"),
            "contradictions_verified": _count(
                "SELECT COUNT(*) FROM contradictions WHERE verified_both_grounded = 1"
            ),
        }


__all__ = ["LiteratureGraphStore"]
