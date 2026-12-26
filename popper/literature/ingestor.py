"""Corpus ingestor for structured paper/claim/citation JSON bundles and Scoop outputs.

Enforces cryptographic span grounding on every ingested claim and citation edge.
Poisoned/fabricated quotes or `abstract_only` papers claiming fulltext are
quarantined (`grounded=False`) and NEVER promoted to `verified_both_grounded=True`.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import ProtocolError, portable_path, read_json
from .graph_store import LiteratureGraphStore
from .schema import (
    ACCESS_TIERS,
    CITATION_RELATIONS,
    CLAIM_TYPES,
    CONTRADICTION_TYPES,
    CitationEdge,
    ClaimNode,
    ContradictionEdge,
    PaperNode,
    make_claim_id,
    make_contradiction_id,
    make_ft_id,
)
from .span_grounding import normalize_text, sha256_text, verify_span_grounding

_REPARSE_ATTRIBUTE = 0x400


def _is_symlink_or_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attrs & _REPARSE_ATTRIBUTE)
    except OSError:
        return False


def _read_contained_text(root: Path, rel_path: str) -> str | None:
    norm = portable_path(rel_path)
    if norm is None:
        raise ProtocolError(f"Unsafe relative fulltext path: {rel_path!r}")
    root_resolved = root.resolve()
    candidate = root_resolved / norm
    cur = candidate
    while True:
        if _is_symlink_or_reparse(cur):
            raise ProtocolError(f"Symlink/reparse point rejected: {rel_path!r}")
        if cur == root_resolved:
            break
        if cur == cur.parent:
            raise ProtocolError(f"Fulltext path escapes corpus root: {rel_path!r}")
        cur = cur.parent
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ProtocolError(f"Fulltext path escapes corpus root: {rel_path!r}")
    if not resolved.is_file():
        return None
    return resolved.read_text(encoding="utf-8", errors="strict")


def ingest_corpus_bundle(
    store: LiteratureGraphStore,
    bundle: dict[str, Any] | str | Path,
    *,
    base_dir: Path | None = None,
    rebuild: bool = False,
) -> dict[str, Any]:
    """Ingest a structured JSON bundle (dict or file path) into `LiteratureGraphStore`."""
    if isinstance(bundle, (str, Path)):
        bundle_path = Path(bundle).resolve()
        if _is_symlink_or_reparse(bundle_path) or not bundle_path.is_file():
            raise ProtocolError(f"Corpus bundle file not found or unsafe: {bundle_path.name}")
        data = read_json(bundle_path)
        root_dir = base_dir.resolve() if base_dir is not None else bundle_path.parent
    elif isinstance(bundle, dict):
        data = bundle
        root_dir = base_dir.resolve() if base_dir is not None else None
    else:
        raise ProtocolError("bundle must be a dict or JSON file path")

    if not isinstance(data, dict):
        raise ProtocolError("Corpus bundle JSON must be an object")

    if rebuild:
        store.clear()

    fulltexts: dict[str, str] = {}
    paper_access: dict[str, str] = {}
    paper_ft_ids: dict[str, str | None] = {}
    papers_ingested = 0

    for item in data.get("papers") or []:
        if not isinstance(item, dict):
            continue
        paper_id = str(item.get("paper_id") or "").strip()
        title = str(item.get("title") or "").strip()
        if not paper_id or not title:
            raise ProtocolError("Each paper entry requires non-empty paper_id and title")
        claimed_tier = str(item.get("access_tier") or "abstract_only").strip()
        if claimed_tier not in ACCESS_TIERS:
            raise ProtocolError(f"Invalid paper access_tier: {claimed_tier!r}")

        raw_fulltext = item.get("fulltext")
        if raw_fulltext is None and isinstance(item.get("fulltext_path"), str) and root_dir is not None:
            raw_fulltext = _read_contained_text(root_dir, item["fulltext_path"])

        has_real_fulltext = isinstance(raw_fulltext, str) and bool(raw_fulltext.strip())
        # An abstract_only paper NEVER gets fulltext tier; a claimed fulltext paper without text is downgraded
        effective_tier = "fulltext" if (claimed_tier == "fulltext" and has_real_fulltext) else "abstract_only"
        ft_sha: str | None = None
        ft_id: str | None = None
        if effective_tier == "fulltext":
            norm_ft = normalize_text(raw_fulltext)
            ft_sha = sha256_text(norm_ft)
            ft_id = item.get("ft_id") if isinstance(item.get("ft_id"), str) and item["ft_id"].strip() else make_ft_id(paper_id, ft_sha)
            fulltexts[paper_id] = raw_fulltext
        paper_access[paper_id] = effective_tier
        paper_ft_ids[paper_id] = ft_id

        year = item.get("year")
        paper = PaperNode(
            paper_id=paper_id,
            title=title,
            year=year if type(year) is int else None,
            doi=item.get("doi") if isinstance(item.get("doi"), str) else None,
            arxiv_id=item.get("arxiv_id") if isinstance(item.get("arxiv_id"), str) else None,
            access_tier=effective_tier,
            fulltext_sha256=ft_sha,
            ft_id=ft_id,
            metadata=item.get("metadata") if isinstance(item.get("metadata"), dict) else {},
        )
        store.upsert_paper(paper)
        papers_ingested += 1

    claims_grounded = 0
    claims_quarantined = 0
    for item in data.get("claims") or []:
        if not isinstance(item, dict):
            continue
        paper_id = str(item.get("paper_id") or "").strip()
        claim_type = str(item.get("claim_type") or "finding").strip()
        if claim_type not in CLAIM_TYPES:
            raise ProtocolError(f"Invalid claim_type: {claim_type!r}")
        statement = str(item.get("statement") or "").strip()
        if not paper_id or not statement:
            raise ProtocolError("Each claim requires non-empty paper_id and statement")
        quote = item.get("quote") if isinstance(item.get("quote"), str) else ""
        expected_sha = item.get("span_sha256") if isinstance(item.get("span_sha256"), str) and item["span_sha256"].strip() else None
        char_start = item.get("char_start")
        char_end = item.get("char_end")
        tier = paper_access.get(paper_id, "abstract_only")
        ver = verify_span_grounding(
            fulltexts.get(paper_id),
            quote,
            expected_sha256=expected_sha,
            char_start=char_start,
            char_end=char_end,
            access_tier=tier,
        )
        claim_id = (
            item["claim_id"].strip()
            if isinstance(item.get("claim_id"), str) and item["claim_id"].strip()
            else make_claim_id(paper_id, claim_type, statement, ver.span_sha256 or quote)
        )
        claim = ClaimNode(
            claim_id=claim_id,
            paper_id=paper_id,
            claim_type=claim_type,
            statement=statement,
            ft_id=paper_ft_ids.get(paper_id),
            quote=ver.normalized_quote if ver.grounded else quote,
            char_start=ver.char_start,
            char_end=ver.char_end,
            span_sha256=ver.span_sha256,
            grounded=ver.grounded,
            rejection_reason=ver.rejection_reason,
        )
        stored = store.upsert_claim(claim)
        if stored.grounded:
            claims_grounded += 1
        else:
            claims_quarantined += 1

    citations_grounded = 0
    citations_quarantined = 0
    for item in data.get("citations") or []:
        if not isinstance(item, dict):
            continue
        citing_id = str(item.get("citing_paper_id") or "").strip()
        cited_id = str(item.get("cited_paper_id") or "").strip()
        relation = str(item.get("relation") or "mentions").strip()
        if relation not in CITATION_RELATIONS:
            raise ProtocolError(f"Invalid citation relation: {relation!r}")
        quote = item.get("quote") if isinstance(item.get("quote"), str) else ""
        expected_sha = item.get("span_sha256") if isinstance(item.get("span_sha256"), str) and item["span_sha256"].strip() else None
        tier = paper_access.get(citing_id, "abstract_only")
        ver = verify_span_grounding(
            fulltexts.get(citing_id),
            quote,
            expected_sha256=expected_sha,
            char_start=item.get("char_start"),
            char_end=item.get("char_end"),
            access_tier=tier,
        )
        edge = CitationEdge(
            citing_paper_id=citing_id,
            cited_paper_id=cited_id,
            relation=relation,
            quote=ver.normalized_quote if ver.grounded else quote,
            char_start=ver.char_start,
            char_end=ver.char_end,
            span_sha256=ver.span_sha256,
            grounded=ver.grounded,
            rejection_reason=ver.rejection_reason,
        )
        stored_edge = store.upsert_citation(edge)
        if stored_edge.grounded:
            citations_grounded += 1
        else:
            citations_quarantined += 1

    contradictions_verified = 0
    contradictions_unverified = 0
    for item in data.get("contradictions") or []:
        if not isinstance(item, dict):
            continue
        claim_a_id = str(item.get("claim_a_id") or "").strip()
        claim_b_id = str(item.get("claim_b_id") or "").strip()
        ctype = str(item.get("contradiction_type") or "empirical_conflict").strip()
        if ctype not in CONTRADICTION_TYPES:
            raise ProtocolError(f"Invalid contradiction_type: {ctype!r}")
        summary = str(item.get("summary") or "").strip()
        cid = (
            item["contradiction_id"].strip()
            if isinstance(item.get("contradiction_id"), str) and item["contradiction_id"].strip()
            else make_contradiction_id(claim_a_id, claim_b_id, ctype)
        )
        stored_ctr = store.upsert_contradiction(
            ContradictionEdge(
                contradiction_id=cid,
                claim_a_id=claim_a_id,
                claim_b_id=claim_b_id,
                contradiction_type=ctype,
                summary=summary,
                verified_both_grounded=False,  # recomputed authoritatively by LiteratureGraphStore
            )
        )
        if stored_ctr.verified_both_grounded:
            contradictions_verified += 1
        else:
            contradictions_unverified += 1

    return {
        "papers_ingested": papers_ingested,
        "claims_grounded": claims_grounded,
        "claims_quarantined": claims_quarantined,
        "citations_grounded": citations_grounded,
        "citations_quarantined": citations_quarantined,
        "contradictions_verified": contradictions_verified,
        "contradictions_unverified": contradictions_unverified,
        "stats": store.stats(),
    }


def ingest_scoop_directory(
    store: LiteratureGraphStore,
    scoop_dir: str | Path,
    *,
    rebuild: bool = False,
) -> dict[str, Any]:
    """Ingest a Scoop output directory (`step2.json`, `step5.json`, `papers/*.txt`) into `LiteratureGraphStore`."""
    root = Path(scoop_dir).resolve()
    if _is_symlink_or_reparse(root) or not root.is_dir():
        raise ProtocolError(f"Scoop directory not found or unsafe: {root.name}")

    step2_path = root / "step2.json"
    step5_path = root / "step5.json"
    step2 = read_json(step2_path) if step2_path.is_file() else {}
    step5 = read_json(step5_path) if step5_path.is_file() else {}

    meta_by_id: dict[str, dict[str, Any]] = {}
    for p in (step2.get("papers") or []) if isinstance(step2, dict) else []:
        if isinstance(p, dict) and isinstance(p.get("paper_id"), str) and p["paper_id"].strip():
            meta_by_id[p["paper_id"].strip()] = p

    papers_bundle: list[dict[str, Any]] = []
    claims_bundle: list[dict[str, Any]] = []
    seen_pids: set[str] = set()

    step5_papers = (step5.get("papers") or []) if isinstance(step5, dict) else []
    for entry in step5_papers:
        if not isinstance(entry, dict):
            continue
        pid = str(entry.get("paper_id") or "").strip()
        if not pid:
            continue
        seen_pids.add(pid)
        meta = meta_by_id.get(pid, {})
        title = str(entry.get("title") or meta.get("title") or pid).strip()
        access = "fulltext" if entry.get("access") == "fulltext" else "abstract_only"
        rel_txt = f"papers/{pid}.txt"
        fulltext = _read_contained_text(root, rel_txt) if access == "fulltext" else None
        if access == "fulltext" and fulltext is None:
            access = "abstract_only"
        papers_bundle.append({
            "paper_id": pid,
            "title": title,
            "year": meta.get("year") if type(meta.get("year")) is int else None,
            "doi": meta.get("doi") if isinstance(meta.get("doi"), str) else None,
            "arxiv_id": meta.get("arxiv_id") if isinstance(meta.get("arxiv_id"), str) else None,
            "access_tier": access,
            "fulltext": fulltext,
            "metadata": {"source": "scoop"},
        })
        for raw_claim in entry.get("claims") or []:
            if isinstance(raw_claim, dict):
                claims_bundle.append({**raw_claim, "paper_id": pid})
        for passage in entry.get("passages") or []:
            if isinstance(passage, str) and passage.strip():
                claims_bundle.append({
                    "paper_id": pid,
                    "claim_type": "finding",
                    "statement": passage.strip()[:240],
                    "quote": passage,
                })
            elif isinstance(passage, dict) and isinstance(passage.get("quote") or passage.get("text"), str):
                q = passage.get("quote") or passage.get("text")
                claims_bundle.append({
                    "paper_id": pid,
                    "claim_type": passage.get("claim_type", "finding"),
                    "statement": str(passage.get("statement") or q).strip()[:240],
                    "quote": q,
                })

    for pid, meta in sorted(meta_by_id.items()):
        if pid in seen_pids:
            continue
        rel_txt = f"papers/{pid}.txt"
        fulltext = _read_contained_text(root, rel_txt)
        papers_bundle.append({
            "paper_id": pid,
            "title": str(meta.get("title") or pid).strip(),
            "year": meta.get("year") if type(meta.get("year")) is int else None,
            "doi": meta.get("doi") if isinstance(meta.get("doi"), str) else None,
            "arxiv_id": meta.get("arxiv_id") if isinstance(meta.get("arxiv_id"), str) else None,
            "access_tier": "fulltext" if fulltext else "abstract_only",
            "fulltext": fulltext,
            "metadata": {"source": "scoop_step2"},
        })

    return ingest_corpus_bundle(
        store,
        {"papers": papers_bundle, "claims": claims_bundle},
        base_dir=root,
        rebuild=rebuild,
    )


def ingest_corpus(
    store: LiteratureGraphStore,
    source: dict[str, Any] | str | Path,
    *,
    rebuild: bool = False,
) -> dict[str, Any]:
    """Unified corpus ingestion supporting JSON bundles, Scoop directories, or corpus folders."""
    if isinstance(source, dict):
        return ingest_corpus_bundle(store, source, rebuild=rebuild)
    path = Path(source).resolve()
    if _is_symlink_or_reparse(path) or not path.exists():
        raise ProtocolError(f"Corpus source does not exist or is unsafe: {path.name}")
    if path.is_file():
        return ingest_corpus_bundle(store, path, rebuild=rebuild)
    if (path / "step5.json").is_file() or (path / "step2.json").is_file():
        return ingest_scoop_directory(store, path, rebuild=rebuild)
    corpus_json = path / "corpus.json"
    if corpus_json.is_file():
        return ingest_corpus_bundle(store, corpus_json, base_dir=path, rebuild=rebuild)
    json_files = sorted(p for p in path.glob("*.json") if p.is_file() and not _is_symlink_or_reparse(p))
    if not json_files:
        raise ProtocolError(f"No supported corpus files found in directory: {path.name}")
    if rebuild:
        store.clear()
    totals = {
        "papers_ingested": 0,
        "claims_grounded": 0,
        "claims_quarantined": 0,
        "citations_grounded": 0,
        "citations_quarantined": 0,
        "contradictions_verified": 0,
        "contradictions_unverified": 0,
    }
    for jf in json_files:
        res = ingest_corpus_bundle(store, jf, base_dir=path, rebuild=False)
        for k in totals:
            totals[k] += res[k]
    totals["stats"] = store.stats()
    return totals


__all__ = [
    "ingest_corpus",
    "ingest_corpus_bundle",
    "ingest_scoop_directory",
]
