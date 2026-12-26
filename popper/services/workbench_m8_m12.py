"""Strictly read-only M8–M12 workbench projection service.

Exposes M8 (Literature Graph & Charter), M10 (5-Role Research Swarm),
M11 (Causal Mechanism & Intervention Battery), and M12 (Proof-Carrying Paper &
Adversarial Peer Review) artifacts to the frontend workbench.

Hard invariants:
- Strictly READ-ONLY: opens SQLite indexes with `?mode=ro` and never mutates
  any file, `research.sqlite`, or holdout artifact.
- Strict path containment, symlink/reparse rejection, and forbidden-name
  blocklist (`holdout*`, `oracle*`, `test.json`, `research.sqlite*`,
  `holdout.sqlite*`, `model-calls.sqlite*`, `knowledge.sqlite*`, `.popper-index`).
- Graceful `{available: False, ...}` responses when artifacts are absent.
"""
from __future__ import annotations

import fnmatch
import os
from pathlib import Path, PurePosixPath
from typing import Any

from ..core import ProtocolError, portable_path, read_json
from .base import HostService

WORKBENCH_M8_M12_SCHEMA_VERSION = "popper.workbench-m8-m12/v1"
_REPARSE_ATTRIBUTE = 0x400
_MAX_TEXT_BYTES = 512 * 1024
_FORBIDDEN_PATTERNS = (
    "holdout*",
    "oracle*",
    "test.json",
    "research.sqlite*",
    "holdout.sqlite*",
    "model-calls.sqlite*",
    "knowledge.sqlite*",
    ".popper-index",
    ".git",
)


def _is_symlink_or_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attrs & _REPARSE_ATTRIBUTE)
    except OSError:
        return False


def _is_forbidden_rel(rel: str) -> bool:
    parts = PurePosixPath(rel).parts
    lower = rel.casefold()
    for pat in _FORBIDDEN_PATTERNS:
        pat_cf = pat.casefold()
        if fnmatch.fnmatch(lower, pat_cf) or any(fnmatch.fnmatch(p.casefold(), pat_cf) for p in parts):
            return True
    return False


def _resolve_contained(root: Path, rel_path: str, *, expect_dir: bool = False) -> Path | None:
    norm = portable_path(rel_path)
    if norm is None or _is_forbidden_rel(norm):
        return None
    root_res = root.resolve()
    if _is_symlink_or_reparse(root_res) or not root_res.is_dir():
        return None
    candidate = root_res / norm
    cur = candidate
    while True:
        if cur.exists() or cur.is_symlink():
            if _is_symlink_or_reparse(cur):
                return None
        if cur == root_res:
            break
        if cur == cur.parent:
            return None
        cur = cur.parent
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root_res):
        return None
    if expect_dir:
        return resolved if resolved.is_dir() else None
    return resolved if resolved.is_file() else None


def _read_bounded_text(path: Path | None) -> str | None:
    if path is None or not path.is_file() or _is_symlink_or_reparse(path):
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) > _MAX_TEXT_BYTES:
        data = data[:_MAX_TEXT_BYTES]
    return data.decode("utf-8", errors="replace")


def _read_safe_json(path: Path | None) -> Any:
    if path is None or not path.is_file() or _is_symlink_or_reparse(path):
        return None
    try:
        return read_json(path)
    except (OSError, ValueError, ProtocolError):
        return None


class WorkbenchM8M12Service(HostService):
    """Read-only M8–M12 projection service attached to Workstation."""

    def _artifact_roots(self) -> list[Path]:
        candidates: list[Path] = []
        seen: set[Path] = set()

        def _add(raw: Any) -> None:
            if raw is None:
                return
            try:
                p = Path(raw).resolve()
            except (TypeError, ValueError, OSError):
                return
            if p in seen or _is_symlink_or_reparse(p) or not p.is_dir():
                return
            seen.add(p)
            candidates.append(p)

        for root in getattr(self._host, "workbench_artifact_roots", ()) or ():
            _add(root)
        env_showcase = os.environ.get("POPPER_WORKBENCH_SHOWCASE_DIR", "").strip()
        if env_showcase:
            _add(env_showcase)
        _add(getattr(self._host, "project", None))
        for run_dir in getattr(self._host, "research_runs", ()) or ():
            _add(run_dir)
        return candidates

    def _find_file(self, *rel_candidates: str) -> tuple[Path | None, Path | None]:
        for root in self._artifact_roots():
            for rel in rel_candidates:
                found = _resolve_contained(root, rel, expect_dir=False)
                if found is not None:
                    return root, found
        return None, None

    def _find_paper_dir(self) -> tuple[Path | None, Path | None]:
        for root in self._artifact_roots():
            for rel in ("paper_out", "paper"):
                d = _resolve_contained(root, rel, expect_dir=True)
                if d is not None and _resolve_contained(d, "paper-manifest.json") is not None:
                    return root, d
        return None, None

    def workbench_overview_payload(self) -> dict[str, Any]:
        lit_root, lit_db = self._find_file("literature_graph.sqlite", ".popper-workbench/literature_graph.sqlite")
        swarm_root, swarm_db = self._find_file("debate.sqlite", ".popper-workbench/debate.sqlite")
        mech_root, mech_prog = self._find_file("mechanism_program.json", "mechanism_verdict.json", "battery.json")
        paper_root, paper_dir = self._find_paper_dir()
        active_root = lit_root or swarm_root or mech_root or paper_root
        return {
            "schema_version": WORKBENCH_M8_M12_SCHEMA_VERSION,
            "authority_boundary": "single_scientific_authority",
            "holdout_sealed": True,
            "available": {
                "literature": lit_db is not None,
                "swarm": swarm_db is not None,
                "mechanism": mech_prog is not None,
                "paper": paper_dir is not None,
            },
            "active_root_label": active_root.name if active_root is not None else None,
        }

    def workbench_m8_literature_payload(
        self,
        *,
        topic: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        root, lit_db = self._find_file("literature_graph.sqlite", ".popper-workbench/literature_graph.sqlite")
        if root is None or lit_db is None:
            return {
                "schema_version": WORKBENCH_M8_M12_SCHEMA_VERSION,
                "available": False,
                "root_label": None,
                "stats": {},
                "papers": [],
                "claims": [],
                "citations": [],
                "contradictions": [],
                "knowledge_gaps": [],
                "charter": None,
                "charter_verification": None,
            }

        from ..literature import LiteratureGraphStore
        from ..research.charter import validate_charter

        safe_limit = max(1, min(50, int(limit)))
        with LiteratureGraphStore(lit_db, readonly=True) as store:
            stats = store.stats()
            papers = [p.to_dict() for p in store.list_papers()]
            claims = [c.to_dict() for c in store.list_claims()]
            citations = [e.to_dict() for e in store.list_citations()]
            contradictions = store.find_contradictions(topic=topic, verified_only=False)
            gaps = [g.to_dict() for g in store.find_knowledge_gaps(limit=safe_limit, topic=topic)]

            charter_path = _resolve_contained(root, "charter.json")
            charter = _read_safe_json(charter_path)
            charter_verification = None
            if isinstance(charter, dict):
                try:
                    charter_verification = validate_charter(charter, store).to_dict()
                except Exception as exc:
                    charter_verification = {"ok": False, "error": str(exc), "issues": []}

        return {
            "schema_version": WORKBENCH_M8_M12_SCHEMA_VERSION,
            "available": True,
            "root_label": root.name,
            "stats": stats,
            "papers": papers,
            "claims": claims,
            "citations": citations,
            "contradictions": contradictions,
            "knowledge_gaps": gaps,
            "charter": charter,
            "charter_verification": charter_verification,
        }

    def workbench_m10_swarm_payload(self) -> dict[str, Any]:
        root, debate_db = self._find_file("debate.sqlite", ".popper-workbench/debate.sqlite")
        if root is None or debate_db is None:
            return {
                "schema_version": WORKBENCH_M8_M12_SCHEMA_VERSION,
                "available": False,
                "root_label": None,
                "summary": None,
                "chain_verification": None,
                "envelopes": [],
                "decisions": [],
                "authority_boundary": "single_scientific_authority",
                "confirmation_unlocked": False,
            }

        from ..swarm import SwarmDebateStore

        with SwarmDebateStore(debate_db, readonly=True) as store:
            chain = store.verify_chain()
            summary = store.summary()
            envelopes = store.list_envelopes()
            decisions = store.list_decisions()

        return {
            "schema_version": WORKBENCH_M8_M12_SCHEMA_VERSION,
            "available": True,
            "root_label": root.name,
            "summary": summary,
            "chain_verification": chain,
            "envelopes": envelopes,
            "decisions": decisions,
            "authority_boundary": "single_scientific_authority",
            "confirmation_unlocked": False,
        }

    def workbench_m11_mechanism_payload(self) -> dict[str, Any]:
        root, marker = self._find_file("mechanism_program.json", "mechanism_verdict.json", "battery.json")
        if root is None or marker is None:
            return {
                "schema_version": WORKBENCH_M8_M12_SCHEMA_VERSION,
                "available": False,
                "root_label": None,
                "program": None,
                "battery": None,
                "results": [],
                "verdict": None,
                "evaluator_receipts": [],
            }

        program = _read_safe_json(_resolve_contained(root, "mechanism_program.json"))
        battery = _read_safe_json(_resolve_contained(root, "battery.json"))
        results = _read_safe_json(_resolve_contained(root, "intervention_results.json")) or []
        verdict = _read_safe_json(_resolve_contained(root, "mechanism_verdict.json"))

        receipts: list[dict[str, Any]] = []
        for name in ("eval_benchmark.json", "eval_conservation.json", "evaluation_receipt.json"):
            rec = _read_safe_json(_resolve_contained(root, name))
            if isinstance(rec, dict):
                receipts.append(rec)

        return {
            "schema_version": WORKBENCH_M8_M12_SCHEMA_VERSION,
            "available": True,
            "root_label": root.name,
            "program": program,
            "battery": battery,
            "results": results if isinstance(results, list) else [],
            "verdict": verdict,
            "evaluator_receipts": receipts,
        }

    def workbench_m12_paper_payload(self) -> dict[str, Any]:
        root, paper_dir = self._find_paper_dir()
        if root is None or paper_dir is None:
            return {
                "schema_version": WORKBENCH_M8_M12_SCHEMA_VERSION,
                "available": False,
                "root_label": None,
                "paper_ast": None,
                "verification": None,
                "peer_review": None,
                "manuscript_md": None,
                "manuscript_tex": None,
                "manifest": None,
            }

        from ..literature import LiteratureGraphStore
        from ..paper import AdversarialPeerReviewer, verify_compiled_paper

        lit_db = _resolve_contained(root, "literature_graph.sqlite")
        if lit_db is None:
            _, lit_db = self._find_file("literature_graph.sqlite", ".popper-workbench/literature_graph.sqlite")

        lit_store = LiteratureGraphStore(lit_db, readonly=True) if lit_db is not None else None
        try:
            verification = verify_compiled_paper(paper_dir, literature_store=lit_store).to_dict()
            peer_review = AdversarialPeerReviewer().review(paper_dir, literature_store=lit_store).to_dict()
        finally:
            if lit_store is not None:
                lit_store.close()

        return {
            "schema_version": WORKBENCH_M8_M12_SCHEMA_VERSION,
            "available": True,
            "root_label": root.name,
            "paper_ast": _read_safe_json(_resolve_contained(paper_dir, "paper_ast.json")),
            "verification": verification,
            "peer_review": peer_review,
            "manuscript_md": _read_bounded_text(_resolve_contained(paper_dir, "manuscript.md")),
            "manuscript_tex": _read_bounded_text(_resolve_contained(paper_dir, "manuscript.tex")),
            "manifest": _read_safe_json(_resolve_contained(paper_dir, "paper-manifest.json")),
        }


__all__ = ["WORKBENCH_M8_M12_SCHEMA_VERSION", "WorkbenchM8M12Service"]
