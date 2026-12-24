"""Rebuildable read-only cross-study knowledge index and in-study evolution context.

Layer 1 (in-study): ``project_study_evolution_context`` projects bounded
hypothesis lineage edges, refuted/failed dead-end patterns, and signatures to
avoid into ``ResearchRuntime.context()``, strictly respecting ``dev_split_active``
so full-``dev`` / ``dev_select`` verdicts are never leaked.

Layer 2 (cross-study): ``rebuild_knowledge_index`` builds ``.popper-index/knowledge.sqlite``
from existing study directories strictly read-only (``ResearchStore(..., readonly=True)``
and ``?mode=ro``), never touching holdout seals, labels, or secrets.
``query_knowledge_priors`` reads ``knowledge.sqlite`` with ``?mode=ro``, strips all
``confirmation``-derived records from overlapping studies, filters poisoned text,
and projects bounded priors tagged ``"trust": "unverified_prior_memory"``.
"""
from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any
import uuid

from ..core import ProtocolError, canonical, digest, read_json
from .diagnostics import load_diagnostics, sanitize_diagnostic_text
from .fulltext_context import load_fulltext_excerpts
from .literature_context import load_literature_hits
from .memory_context import validate_memory_text
from .scoop_context import load_scoop_hits
from .store import ResearchStore

KNOWLEDGE_INDEX_SCHEMA_VERSION = 1
PRIOR_MAX_ENTRIES = 6
PRIOR_MAX_CHARS = 1500

EVOLUTION_CONTEXT_SCHEMA = "research-evolution-context/v1"
EVOLUTION_CONTEXT_MAX_BYTES = 4096
EVOLUTION_REFUTED_LIMIT = 8
EVOLUTION_EDGES_LIMIT = 16

RETRIEVAL_PRIORS_SCHEMA = "research-retrieval-priors/v1"

_REPARSE_ATTRIBUTE = 0x400
_SKIP_SCAN_DIRS = frozenset({
    ".popper-index",
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
})
_FORBIDDEN_FILENAMES = frozenset({
    "holdout-seal.json",
    "oracle-private.json",
    "test.json",
    "holdout.sqlite",
})
_FORBIDDEN_JSON_KEYS = frozenset({
    "holdout_rows",
    "holdout_labels",
    "holdout_ids",
    "oracle_private",
    "popper_api_key",
    "test_labels",
    "hidden_truth",
    "ground_truth",
})
_ABS_VALUE_START_RE = re.compile(r"(?:[A-Za-z]:[\\/]|^\\\\|^/)")
_SKIP_INPUT_HASH_NAMES = frozenset({
    "judgment-protocol.json",
    "followup-lineage.json",
    "experiment.json",
})
_MAX_SCAN_DEPTH = 8
_MAX_SCAN_DIRS = 4000


def _is_symlink_or_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attrs & _REPARSE_ATTRIBUTE)
    except OSError:
        return False


def _has_plain_ancestors(path: Path, stop_at: Path | None = None) -> bool:
    cur = path
    while True:
        if _is_symlink_or_reparse(cur):
            return False
        if stop_at is not None:
            try:
                if cur.resolve() == stop_at.resolve():
                    return True
            except OSError:
                return False
        if cur == cur.parent:
            return True
        cur = cur.parent


def _contains_forbidden_keys(obj: Any) -> str | None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(key, str) and key.casefold() in _FORBIDDEN_JSON_KEYS:
                return key
            found = _contains_forbidden_keys(value)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _contains_forbidden_keys(item)
            if found is not None:
                return found
    return None


def _parse_json_field(val: Any, default: Any):
    if isinstance(val, (dict, list)):
        return val
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            return parsed
        except (ValueError, TypeError):
            return default
    return default


def _safe_memory_text(text: Any, *, max_chars: int = 240) -> str | None:
    """Sanitize and validate text; returns None if empty or poisoned."""
    if text is None:
        return None
    raw = text if isinstance(text, str) else str(text)
    if not raw.strip():
        return None
    try:
        validate_memory_text(raw)
    except ProtocolError:
        return None
    cleaned = sanitize_diagnostic_text(raw, max_chars=max_chars)
    if not cleaned:
        return None
    try:
        validate_memory_text(cleaned)
    except ProtocolError:
        return None
    return cleaned


def _validate_raw_source_strings(*values: Any) -> bool:
    """Return True iff every non-empty raw string passes validate_memory_text."""
    for val in values:
        if val is None:
            continue
        if isinstance(val, (dict, list, tuple)):
            try:
                validate_memory_text(val)
            except ProtocolError:
                return False
        else:
            s = val if isinstance(val, str) else str(val)
            if s.strip():
                try:
                    validate_memory_text(s)
                except ProtocolError:
                    return False
    return True


def _scrub_json_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            if isinstance(key, str) and key.casefold() in _FORBIDDEN_JSON_KEYS:
                continue
            out[key] = _scrub_json_obj(value)
        return out
    if isinstance(obj, list):
        return [_scrub_json_obj(item) for item in obj]
    if isinstance(obj, str):
        cleaned = _safe_memory_text(obj, max_chars=240)
        return cleaned if cleaned is not None else "<redacted>"
    return obj


# ---------------------------------------------------------------------------
# Layer 1: In-Study Bounded Evolution & Dead-End Context Projection
# ---------------------------------------------------------------------------


def _store_sidecar_rows(store, method_name: str, study_id: str) -> list[dict]:
    fn = getattr(store, method_name, None)
    if not callable(fn):
        return []
    try:
        rows = fn(study_id)
        return list(rows) if isinstance(rows, list) else []
    except Exception:
        return []


def project_study_evolution_context(
    store,
    run_dir: Path | str | None,
    study_id: str,
    *,
    dev_split_active: bool = False,
) -> dict[str, Any]:
    """Strictly read-only bounded projection of in-study evolution & refuted dead-ends.

    When ``dev_split_active=True``, projects ONLY ``source_split == "dev_diag"``
    failure modes and ``dev_diag`` ``DIAG-*`` entries; full-``dev`` ``refuted_judgment``
    records and the ``judgment`` table fallback are strictly withheld.
    """
    run_path = Path(run_dir) if run_dir is not None else None
    raw_failures = _store_sidecar_rows(store, "list_failure_modes", study_id)
    raw_edges = _store_sidecar_rows(store, "list_lineage_edges", study_id)
    raw_diag_sidecars = _store_sidecar_rows(store, "list_diagnostic_sidecars", study_id)
    diags = load_diagnostics(run_path) if run_path is not None else []
    diags = [d for d in diags if d.get("study_id") in {None, study_id}]

    # Track withheld non-dev_diag DIAG-* IDs when dev_split_active=True
    withheld_diag_ids: set[str] = set()
    allowed_diag_ids: set[str] = set()
    if dev_split_active:
        for ds in raw_diag_sidecars:
            did = ds.get("diag_id")
            if isinstance(did, str):
                if ds.get("source_split") == "dev_diag":
                    allowed_diag_ids.add(did)
                else:
                    withheld_diag_ids.add(did)
        for d in diags:
            did = d.get("diag_id")
            if isinstance(did, str):
                if d.get("source_split") == "dev_diag":
                    allowed_diag_ids.add(did)
                else:
                    withheld_diag_ids.add(did)
        diags = [d for d in diags if d.get("source_split") == "dev_diag"]

    refuted_patterns: list[dict[str, Any]] = []
    seen_pattern_keys: set[tuple[Any, ...]] = set()
    seen_pattern_ids: set[str] = set()

    for fm in raw_failures:
        if fm.get("study_id") not in {None, study_id}:
            continue
        source_split = fm.get("source_split")
        failure_kind = fm.get("failure_kind")
        if source_split not in {"dev", "dev_diag"}:
            continue
        if dev_split_active and (source_split != "dev_diag" or failure_kind == "refuted_judgment"):
            continue
        pid = fm.get("pattern_id")
        if not isinstance(pid, str) or pid in seen_pattern_ids:
            continue
        pattern_data = _parse_json_field(
            fm.get("pattern") if fm.get("pattern") is not None else fm.get("pattern_json"),
            {},
        )
        if not isinstance(pattern_data, dict):
            pattern_data = {}
        diag_refs = _parse_json_field(
            fm.get("diagnostic_refs") if fm.get("diagnostic_refs") is not None else fm.get("diagnostic_refs_json"),
            [],
        )
        if not isinstance(diag_refs, list):
            diag_refs = []
        if dev_split_active:
            diag_refs = [r for r in diag_refs if isinstance(r, str) and r not in withheld_diag_ids]

        raw_reason = (
            pattern_data.get("reason")
            or pattern_data.get("error_type")
            or pattern_data.get("summary")
            or failure_kind
        )
        clean_summary = _safe_memory_text(
            f"{fm.get('hypothesis_id')}@{fm.get('hypothesis_version')} ({failure_kind}): {raw_reason}",
            max_chars=240,
        )
        if clean_summary is None:
            clean_summary = f"{fm.get('hypothesis_id')}@{fm.get('hypothesis_version')} ({failure_kind})"
        sig_hash = fm.get("signature_hash")
        entry = {
            "pattern_id": pid,
            "hypothesis_id": fm.get("hypothesis_id"),
            "hypothesis_version": fm.get("hypothesis_version"),
            "design_id": fm.get("design_id"),
            "source_split": source_split,
            "failure_kind": failure_kind,
            "signature_hash": sig_hash if isinstance(sig_hash, str) else "",
            "summary": clean_summary,
            "diagnostic_refs": [r for r in diag_refs if isinstance(r, str)][:4],
        }
        refuted_patterns.append(entry)
        seen_pattern_ids.add(pid)
        seen_pattern_keys.add((fm.get("hypothesis_id"), fm.get("hypothesis_version"), failure_kind))

    # Fallback for execution failures in DIAG-*.json (unmigrated v2 or missing sidecar)
    for d in diags:
        efm = d.get("execution_failure_mode")
        if not isinstance(efm, dict):
            continue
        hid = d.get("hypothesis_id")
        hver = d.get("hypothesis_version", 1)
        if (hid, hver, "execution_failure") in seen_pattern_keys:
            continue
        source_split = d.get("source_split", "dev")
        if dev_split_active and source_split != "dev_diag":
            continue
        if source_split not in {"dev", "dev_diag"}:
            continue
        error_type = efm.get("error_type") or "ExecutionError"
        reason = efm.get("reason") or error_type
        sig_hash = digest({
            "config_sig": d.get("design_id") or "",
            "failure_kind": "execution_failure",
            "top_feature_index": None,
            "error_type": str(error_type),
        })
        pid = "PAT-" + digest({
            "study_id": study_id,
            "hypothesis_id": hid,
            "hypothesis_version": hver,
            "design_id": d.get("design_id"),
            "revision_id": None,
            "failure_kind": "execution_failure",
            "source_split": source_split,
        })[:20]
        if pid in seen_pattern_ids:
            continue
        clean_summary = _safe_memory_text(
            f"{hid}@v{hver} (execution_failure): {reason}",
            max_chars=240,
        ) or f"{hid}@v{hver} (execution_failure)"
        refuted_patterns.append({
            "pattern_id": pid,
            "hypothesis_id": hid,
            "hypothesis_version": hver,
            "design_id": d.get("design_id"),
            "source_split": source_split,
            "failure_kind": "execution_failure",
            "signature_hash": sig_hash,
            "summary": clean_summary,
            "diagnostic_refs": [d["diag_id"]] if isinstance(d.get("diag_id"), str) else [],
        })
        seen_pattern_ids.add(pid)
        seen_pattern_keys.add((hid, hver, "execution_failure"))

    # Fallback for unmigrated v2 studies: read judgment table ONLY when dev_split_active=False
    if not dev_split_active and store is not None and hasattr(store, "list"):
        try:
            judgments = store.list("judgment") or []
        except Exception:
            judgments = []
        for j in judgments:
            if not isinstance(j, dict):
                continue
            if j.get("study_id") not in {None, study_id}:
                continue
            scope = j.get("scope") or ""
            if not isinstance(scope, str) or not scope.startswith("dev"):
                continue
            if j.get("new_judgment") != "refuted":
                continue
            hid = j.get("hypothesis_id")
            hver = j.get("hypothesis_version", 1)
            if (hid, hver, "refuted_judgment") in seen_pattern_keys:
                continue
            design_id = None
            try:
                designs = [
                    ds for ds in (store.list("design") or [])
                    if ds.get("hypothesis_id") == hid and ds.get("hypothesis_version") == hver
                ]
                if designs:
                    design_id = designs[-1].get("design_id")
            except Exception:
                design_id = None
            matching_diags = [
                d["diag_id"]
                for d in diags
                if d.get("hypothesis_id") == hid and d.get("hypothesis_version") == hver
                and isinstance(d.get("diag_id"), str)
            ]
            top_feat = None
            for d in diags:
                if d.get("hypothesis_id") == hid and d.get("feature_error_signals"):
                    top_feat = d["feature_error_signals"][0].get("feature_index")
                    break
            sig_hash = digest({
                "config_sig": design_id or hid or "",
                "failure_kind": "refuted_judgment",
                "top_feature_index": top_feat,
                "error_type": "refuted",
            })
            pid = "PAT-" + digest({
                "study_id": study_id,
                "hypothesis_id": hid,
                "hypothesis_version": hver,
                "design_id": design_id,
                "revision_id": None,
                "failure_kind": "refuted_judgment",
                "source_split": "dev",
            })[:20]
            if pid in seen_pattern_ids:
                continue
            reason = j.get("reason") or "refuted on dev"
            clean_summary = _safe_memory_text(
                f"{hid}@v{hver} (refuted_judgment): {reason}",
                max_chars=240,
            ) or f"{hid}@v{hver} (refuted_judgment)"
            refuted_patterns.append({
                "pattern_id": pid,
                "hypothesis_id": hid,
                "hypothesis_version": hver,
                "design_id": design_id,
                "source_split": "dev",
                "failure_kind": "refuted_judgment",
                "signature_hash": sig_hash,
                "summary": clean_summary,
                "diagnostic_refs": matching_diags[:4],
            })
            seen_pattern_ids.add(pid)
            seen_pattern_keys.add((hid, hver, "refuted_judgment"))

    # Lineage edges from sidecar (with v2 fallback when sidecar is empty)
    lineage_edges: list[dict[str, Any]] = []
    seen_edge_ids: set[str] = set()
    for edge in raw_edges:
        if edge.get("study_id") not in {None, study_id}:
            continue
        eid = edge.get("edge_id")
        if not isinstance(eid, str) or eid in seen_edge_ids:
            continue
        src_kind = edge.get("source_kind")
        src_id = edge.get("source_id")
        tgt_kind = edge.get("target_kind")
        tgt_id = edge.get("target_id")
        if dev_split_active:
            if src_kind == "diagnostic" and src_id in withheld_diag_ids:
                continue
            if tgt_kind == "diagnostic" and tgt_id in withheld_diag_ids:
                continue
        lineage_edges.append({
            "edge_id": eid,
            "source_kind": src_kind,
            "source_id": src_id,
            "relation": edge.get("relation"),
            "target_kind": tgt_kind,
            "target_id": tgt_id,
        })
        seen_edge_ids.add(eid)

    if not lineage_edges and store is not None and hasattr(store, "list"):
        try:
            hyps = store.list("hypothesis") or []
        except Exception:
            hyps = []
        for h in hyps:
            if not isinstance(h, dict) or h.get("study_id") not in {None, study_id}:
                continue
            ver = h.get("version")
            parent_ver = h.get("parent_version")
            hid = h.get("hypothesis_id")
            if isinstance(hid, str) and type(ver) is int and type(parent_ver) is int:
                src_id = f"{hid}@v{parent_ver}"
                tgt_id = f"{hid}@v{ver}"
                eid = "EDGE-" + digest({
                    "study_id": study_id,
                    "source_kind": "hypothesis",
                    "source_id": src_id,
                    "relation": "revised_to",
                    "target_kind": "hypothesis",
                    "target_id": tgt_id,
                })[:20]
                if eid not in seen_edge_ids:
                    lineage_edges.append({
                        "edge_id": eid,
                        "source_kind": "hypothesis",
                        "source_id": src_id,
                        "relation": "revised_to",
                        "target_kind": "hypothesis",
                        "target_id": tgt_id,
                    })
                    seen_edge_ids.add(eid)

    truncated = (
        len(refuted_patterns) > EVOLUTION_REFUTED_LIMIT
        or len(lineage_edges) > EVOLUTION_EDGES_LIMIT
    )
    bounded_patterns = refuted_patterns[-EVOLUTION_REFUTED_LIMIT:] if len(refuted_patterns) > EVOLUTION_REFUTED_LIMIT else list(refuted_patterns)
    bounded_edges = lineage_edges[-EVOLUTION_EDGES_LIMIT:] if len(lineage_edges) > EVOLUTION_EDGES_LIMIT else list(lineage_edges)
    avoid_sigs: list[str] = []
    for p in bounded_patterns:
        sig = p.get("signature_hash")
        if isinstance(sig, str) and sig and sig not in avoid_sigs:
            avoid_sigs.append(sig)

    result: dict[str, Any] = {
        "schema": EVOLUTION_CONTEXT_SCHEMA,
        "trust": "store_derived_dev_lineage",
        "cannot_substitute_for_observation_or_claim": True,
        "refuted_patterns": bounded_patterns,
        "lineage_edges": bounded_edges,
        "avoid_repeating_signatures": avoid_sigs,
        "truncated": truncated,
    }

    while len(canonical(result).encode("utf-8")) > EVOLUTION_CONTEXT_MAX_BYTES:
        result["truncated"] = True
        if len(result["lineage_edges"]) > 1:
            result["lineage_edges"].pop(0)
        elif len(result["refuted_patterns"]) > 1:
            result["refuted_patterns"].pop(0)
        elif result["lineage_edges"]:
            result["lineage_edges"].pop(0)
        elif result["avoid_repeating_signatures"]:
            result["avoid_repeating_signatures"].pop()
        elif result["refuted_patterns"]:
            result["refuted_patterns"].pop(0)
        else:
            break

    return result


# ---------------------------------------------------------------------------
# Dataset / Intake Fingerprinting (Zero Holdout Content, Excludes split_declaration_sha256)
# ---------------------------------------------------------------------------


def _extract_intake_event_fingerprints(event_type: str, payload: dict[str, Any], out: set[str]) -> None:
    if not isinstance(payload, dict):
        return
    # Explicitly exclude split_declaration_sha256 (hashes split params, not dataset identity).
    if event_type == "dataset_hashed":
        val = payload.get("raw_sha256")
        if isinstance(val, str) and val:
            out.add(f"intake:raw:{val}")
    elif event_type == "holdout_sealed":
        for key, tag in (("seal_sha256", "seal"), ("row_set_sha256", "row_set")):
            val = payload.get(key)
            if isinstance(val, str) and val:
                out.add(f"intake:{tag}:{val}")
    elif event_type == "multisource_registered":
        for key, tag in (
            ("bundle_sha256", "bundle"),
            ("primary_seal_sha256", "seal"),
            ("source_hashes_sha256", "source_hashes"),
        ):
            val = payload.get(key)
            if isinstance(val, str) and val:
                out.add(f"intake:{tag}:{val}")
    elif event_type == "recipe_compiled":
        for key, tag in (
            ("seal_sha256", "seal"),
            ("holdout_row_set_sha256", "row_set"),
            ("input_identity_sha256", "input_identity"),
        ):
            val = payload.get(key)
            if isinstance(val, str) and val:
                if tag == "input_identity":
                    out.add(f"input_identity:{val}")
                else:
                    out.add(f"intake:{tag}:{val}")


def _read_dataset_events_ro(sqlite_path: Path, *, kind_filter: str | None = None) -> list[tuple[str, dict[str, Any]]]:
    if not sqlite_path.is_file() or not _has_plain_ancestors(sqlite_path):
        return []
    conn = sqlite3.connect(f"{sqlite_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    try:
        conn.execute("PRAGMA query_only=ON")
        has_events = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
        ).fetchone()
        if not has_events:
            return []
        if kind_filter is not None:
            rows = conn.execute(
                "SELECT event_type, payload FROM events WHERE kind = ? ORDER BY seq",
                (kind_filter,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT event_type, payload FROM events ORDER BY seq"
            ).fetchall()
        out = []
        for etype, raw_payload in rows:
            try:
                parsed = json.loads(raw_payload)
            except (ValueError, TypeError):
                continue
            if isinstance(etype, str) and isinstance(parsed, dict):
                out.append((etype, parsed))
        return out
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _study_dataset_fingerprints(
    run_dir: Path | str | None,
    *,
    manifest: dict[str, Any] | None = None,
    store=None,
) -> list[str]:
    """Extract non-holdout dataset/lineage fingerprints for cross-study overlap detection.

    Explicitly excludes ``split_declaration_sha256`` to prevent false positives
    between distinct datasets using identical split parameters.
    """
    fps: set[str] = set()
    run_path = Path(run_dir).resolve() if run_dir is not None else None
    if manifest is None and run_path is not None:
        m_path = run_path / "research.json"
        if m_path.is_file() and _has_plain_ancestors(m_path):
            try:
                loaded = read_json(m_path)
                if isinstance(loaded, dict):
                    manifest = loaded
            except (OSError, ValueError, TypeError):
                manifest = None

    if isinstance(manifest, dict):
        fid = manifest.get("family_id")
        if isinstance(fid, str) and fid.strip():
            fps.add(f"family:{fid.strip()}")
        input_identity = manifest.get("input_identity")
        if isinstance(input_identity, dict):
            fps.add(f"input_identity:{digest(input_identity)}")
            input_hashes = input_identity.get("input_hashes")
            if isinstance(input_hashes, dict):
                for rel, hval in input_hashes.items():
                    if not isinstance(rel, str) or not isinstance(hval, str) or not hval:
                        continue
                    folded = rel.casefold()
                    if folded.endswith(".py") or Path(folded).name in _SKIP_INPUT_HASH_NAMES:
                        continue
                    fps.add(f"input_hash:{hval}")
        followup = manifest.get("followup_lineage")
        if isinstance(followup, dict):
            parent_id_sha = followup.get("parent_input_identity_sha256")
            if isinstance(parent_id_sha, str) and parent_id_sha:
                fps.add(f"input_identity:{parent_id_sha}")
            new_conf_sha = followup.get("new_confirmation_sha256")
            if isinstance(new_conf_sha, str) and new_conf_sha:
                fps.add(f"input_hash:{new_conf_sha}")
        project_raw = manifest.get("project")
        if isinstance(project_raw, str) and project_raw.strip():
            intake_db = Path(project_raw) / ".popper-intake" / "intake.sqlite"
            for etype, payload in _read_dataset_events_ro(intake_db):
                _extract_intake_event_fingerprints(etype, payload, fps)

    # Read dataset events from research.sqlite (either via store connection or ?mode=ro)
    if store is not None and hasattr(store, "_conn"):
        try:
            rows = store._conn.execute(
                "SELECT event_type, payload FROM events WHERE kind = 'dataset' ORDER BY seq"
            ).fetchall()
            for etype, raw_payload in rows:
                try:
                    parsed = json.loads(raw_payload)
                except (ValueError, TypeError):
                    continue
                if isinstance(etype, str) and isinstance(parsed, dict):
                    _extract_intake_event_fingerprints(etype, parsed, fps)
        except Exception:
            pass
    elif run_path is not None:
        r_db = run_path / "research.sqlite"
        for etype, payload in _read_dataset_events_ro(r_db, kind_filter="dataset"):
            _extract_intake_event_fingerprints(etype, payload, fps)

    return sorted(fps)


# ---------------------------------------------------------------------------
# Layer 2: Rebuildable Read-Only Cross-Study Sidecar Index
# ---------------------------------------------------------------------------


_KNOWLEDGE_INDEX_DDL = """
CREATE TABLE IF NOT EXISTS index_meta(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS studies(
    study_id TEXT PRIMARY KEY,
    family_id TEXT NOT NULL,
    objective TEXT NOT NULL,
    metric_name TEXT,
    metric_direction TEXT,
    parent_study_id TEXT,
    input_identity_sha256 TEXT,
    dataset_fingerprints_json TEXT NOT NULL,
    source_run_dir TEXT NOT NULL,
    schema_version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS failure_patterns(
    pattern_id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL,
    source_split TEXT NOT NULL,
    failure_kind TEXT NOT NULL,
    signature_hash TEXT NOT NULL,
    summary_text TEXT NOT NULL,
    diagnostic_refs_json TEXT NOT NULL,
    pattern_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fp_study ON failure_patterns(study_id);
CREATE TABLE IF NOT EXISTS lineage_summaries(
    edge_id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    relation TEXT NOT NULL,
    target_id TEXT NOT NULL,
    summary_text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ls_study ON lineage_summaries(study_id);
CREATE TABLE IF NOT EXISTS proven_summaries(
    summary_id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL,
    source_split TEXT NOT NULL,
    metric_name TEXT,
    summary_text TEXT NOT NULL,
    anchor_ids_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ps_study ON proven_summaries(study_id);
CREATE TABLE IF NOT EXISTS literature_anchors(
    anchor_id TEXT NOT NULL,
    study_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title_or_excerpt TEXT NOT NULL,
    PRIMARY KEY(anchor_id, study_id)
);
"""


def _discover_study_dirs(study_roots: list[Path] | tuple[Path, ...] | Path | str) -> list[Path]:
    if isinstance(study_roots, (str, os.PathLike)):
        roots_raw = [study_roots]
    else:
        roots_raw = list(study_roots)
    discovered: dict[Path, Path] = {}
    visited_dirs = 0
    for item in roots_raw:
        root = Path(item)
        if not root.exists() or not root.is_dir() or _is_symlink_or_reparse(root):
            continue
        root_resolved = root.resolve()
        queue: deque[tuple[Path, int]] = deque([(root_resolved, 0)])
        while queue:
            current, depth = queue.popleft()
            visited_dirs += 1
            if visited_dirs > _MAX_SCAN_DIRS:
                break
            if _is_symlink_or_reparse(current):
                continue
            r_json = current / "research.json"
            r_db = current / "research.sqlite"
            if (
                r_json.is_file()
                and r_db.is_file()
                and not _is_symlink_or_reparse(r_json)
                and not _is_symlink_or_reparse(r_db)
            ):
                resolved = current.resolve()
                discovered[resolved] = resolved
            if depth >= _MAX_SCAN_DEPTH:
                continue
            try:
                children = sorted(current.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for entry in children:
                if not entry.is_dir() or _is_symlink_or_reparse(entry):
                    continue
                if entry.name in _SKIP_SCAN_DIRS or entry.name == ".popper-intake":
                    continue
                queue.append((entry, depth + 1))
    return sorted(discovered.values(), key=lambda p: p.as_posix())


def _detect_source_dev_split_active(
    run_dir: Path,
    project_path: Path | None,
    diag_sidecars: list[dict],
    failure_modes: list[dict],
    diags: list[dict],
) -> bool:
    if (run_dir / "dev_folds.json").is_file():
        return True
    if any(ds.get("source_split") == "dev_diag" for ds in diag_sidecars):
        return True
    if any(fm.get("source_split") == "dev_diag" for fm in failure_modes):
        return True
    if any(d.get("source_split") == "dev_diag" for d in diags):
        return True
    if project_path is not None and project_path.is_dir() and _has_plain_ancestors(project_path):
        for fname in ("experiment.json", "judgment-protocol.json"):
            fpath = project_path / fname
            if fpath.is_file() and not _is_symlink_or_reparse(fpath):
                try:
                    data = read_json(fpath)
                except (OSError, ValueError, TypeError):
                    data = None
                if isinstance(data, dict) and data.get("dev_split_policy") is not None:
                    return True
    return False


def _qualitative_failure_summary(
    study_id: str,
    hid: str,
    hver: int | Any,
    failure_kind: str,
    mechanism: str | None,
    error_or_reason: str | None,
    top_feature: str | None,
) -> str | None:
    if not _validate_raw_source_strings(mechanism, error_or_reason, top_feature):
        return None
    parts = [f"Prior study {study_id} {hid}@v{hver} failed ({failure_kind})"]
    if mechanism:
        clean_mech = _safe_memory_text(mechanism, max_chars=96)
        if clean_mech is None:
            return None
        parts.append(f"mechanism: {clean_mech}")
    if top_feature:
        clean_feat = _safe_memory_text(top_feature, max_chars=48)
        if clean_feat:
            parts.append(f"feature_signal: {clean_feat}")
    if error_or_reason:
        clean_err = _safe_memory_text(error_or_reason, max_chars=80)
        if clean_err:
            parts.append(f"detail: {clean_err}")
    summary = "; ".join(parts)
    return _safe_memory_text(summary, max_chars=240)


def rebuild_knowledge_index(
    study_roots: list[Path | str] | tuple[Path | str, ...] | Path | str,
    index_path: Path | str,
) -> dict[str, Any]:
    """Deterministically rebuild ``.popper-index/knowledge.sqlite`` strictly read-only.

    Opens every source ``research.sqlite`` with ``ResearchStore(..., readonly=True)``
    and ``intake.sqlite`` with ``?mode=ro``, ignores symlinks/reparse points and
    ``.popper-index``, never touches holdout seals/labels/test splits, validates
    raw source text before summarizing, and writes atomically via temp file +
    ``os.replace``.
    """
    target_path = Path(index_path).resolve()
    if _is_symlink_or_reparse(target_path):
        raise ProtocolError(f"Index path cannot be a symlink or reparse point: {target_path.name}")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if _is_symlink_or_reparse(target_path.parent):
        raise ProtocolError(f"Index parent cannot be a symlink or reparse point: {target_path.parent.name}")

    study_dirs = _discover_study_dirs(study_roots)

    studies_rows: list[tuple[Any, ...]] = []
    failure_rows: dict[str, tuple[Any, ...]] = {}
    lineage_rows: dict[str, tuple[Any, ...]] = {}
    proven_rows: dict[str, tuple[Any, ...]] = {}
    anchor_rows: dict[tuple[str, str], tuple[Any, ...]] = {}
    seen_studies: set[str] = set()

    for run_dir in study_dirs:
        manifest_path = run_dir / "research.json"
        db_path = run_dir / "research.sqlite"
        if not _has_plain_ancestors(run_dir):
            continue
        try:
            manifest = read_json(manifest_path)
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(manifest, dict):
            continue
        if _contains_forbidden_keys(manifest) is not None:
            continue
        study_id = manifest.get("study_id")
        if not isinstance(study_id, str) or not study_id.strip() or study_id in seen_studies:
            continue

        project_raw = manifest.get("project")
        project_path = Path(project_raw) if isinstance(project_raw, str) and project_raw.strip() else None

        store = ResearchStore(db_path, readonly=True)
        try:
            study_rec = store.get("study", study_id)
            if study_rec is None:
                continue
            seen_studies.add(study_id)
            schema_ver = store._conn.execute("PRAGMA user_version").fetchone()[0]

            family_id = str(manifest.get("family_id") or study_rec.get("family_id") or "")
            raw_objective = study_rec.get("question") or ""
            clean_objective = _safe_memory_text(raw_objective, max_chars=240) or ""
            metric_spec = manifest.get("metric") if isinstance(manifest.get("metric"), dict) else {}
            metric_name = metric_spec.get("name") if isinstance(metric_spec.get("name"), str) else None
            metric_dir = metric_spec.get("direction") if isinstance(metric_spec.get("direction"), str) else None
            followup = manifest.get("followup_lineage") if isinstance(manifest.get("followup_lineage"), dict) else {}
            parent_study_id = followup.get("parent_study_id") if isinstance(followup.get("parent_study_id"), str) else None
            input_identity = manifest.get("input_identity") if isinstance(manifest.get("input_identity"), dict) else {}
            input_identity_sha = digest(input_identity) if input_identity else None

            fps = _study_dataset_fingerprints(run_dir, manifest=manifest, store=store)
            studies_rows.append((
                study_id,
                family_id,
                clean_objective,
                metric_name,
                metric_dir,
                parent_study_id,
                input_identity_sha,
                canonical(fps),
                run_dir.as_posix(),
                int(schema_ver),
            ))

            diag_sidecars = _store_sidecar_rows(store, "list_diagnostic_sidecars", study_id)
            failure_modes = _store_sidecar_rows(store, "list_failure_modes", study_id)
            lineage_edges = _store_sidecar_rows(store, "list_lineage_edges", study_id)
            diags = [d for d in load_diagnostics(run_dir) if d.get("study_id") in {None, study_id}]
            dev_split_active = _detect_source_dev_split_active(
                run_dir, project_path, diag_sidecars, failure_modes, diags
            )

            hyp_map = {
                h.get("hypothesis_id"): h
                for h in (store.list("hypothesis") or [])
                if isinstance(h, dict) and isinstance(h.get("hypothesis_id"), str)
            }

            # 1. Failure patterns (respecting dev_split_active)
            seen_fm_keys: set[tuple[Any, ...]] = set()
            for fm in failure_modes:
                if fm.get("study_id") not in {None, study_id}:
                    continue
                src_split = fm.get("source_split")
                fkind = fm.get("failure_kind")
                if src_split not in {"dev", "dev_diag"}:
                    continue
                if dev_split_active and (src_split != "dev_diag" or fkind == "refuted_judgment"):
                    continue
                pid = fm.get("pattern_id")
                hid = fm.get("hypothesis_id")
                hver = fm.get("hypothesis_version", 1)
                if not isinstance(pid, str) or not isinstance(hid, str):
                    continue
                p_data = _parse_json_field(
                    fm.get("pattern") if fm.get("pattern") is not None else fm.get("pattern_json"),
                    {},
                )
                if not isinstance(p_data, dict):
                    p_data = {}
                if _contains_forbidden_keys(p_data) is not None:
                    continue
                hyp_obj = hyp_map.get(hid) or {}
                mech = hyp_obj.get("mechanism")
                err_or_reason = p_data.get("error_type") or p_data.get("reason")
                top_feat = None
                signals = p_data.get("top_feature_signals")
                if isinstance(signals, list) and signals and isinstance(signals[0], dict):
                    top_feat = signals[0].get("feature_name")
                summary_text = _qualitative_failure_summary(
                    study_id, hid, hver, str(fkind), mech, err_or_reason, top_feat
                )
                if summary_text is None:
                    continue
                d_refs = _parse_json_field(
                    fm.get("diagnostic_refs") if fm.get("diagnostic_refs") is not None else fm.get("diagnostic_refs_json"),
                    [],
                )
                if not isinstance(d_refs, list):
                    d_refs = []
                d_refs = [r for r in d_refs if isinstance(r, str)]
                scrubbed_p = _scrub_json_obj(p_data)
                failure_rows[pid] = (
                    pid,
                    study_id,
                    src_split,
                    str(fkind),
                    str(fm.get("signature_hash") or ""),
                    summary_text,
                    canonical(d_refs[:4]),
                    canonical(scrubbed_p),
                )
                seen_fm_keys.add((hid, hver, fkind))

            # Fallback from DIAG-*.json execution failures
            for d in diags:
                efm = d.get("execution_failure_mode")
                if not isinstance(efm, dict):
                    continue
                src_split = d.get("source_split", "dev")
                if src_split not in {"dev", "dev_diag"}:
                    continue
                if dev_split_active and src_split != "dev_diag":
                    continue
                hid = d.get("hypothesis_id")
                hver = d.get("hypothesis_version", 1)
                if not isinstance(hid, str) or (hid, hver, "execution_failure") in seen_fm_keys:
                    continue
                hyp_obj = hyp_map.get(hid) or {}
                summary_text = _qualitative_failure_summary(
                    study_id,
                    hid,
                    hver,
                    "execution_failure",
                    hyp_obj.get("mechanism"),
                    efm.get("error_type") or efm.get("reason"),
                    None,
                )
                if summary_text is None:
                    continue
                sig_hash = digest({
                    "config_sig": d.get("design_id") or "",
                    "failure_kind": "execution_failure",
                    "top_feature_index": None,
                    "error_type": str(efm.get("error_type") or "ExecutionError"),
                })
                pid = "PAT-" + digest({
                    "study_id": study_id,
                    "hypothesis_id": hid,
                    "hypothesis_version": hver,
                    "design_id": d.get("design_id"),
                    "revision_id": None,
                    "failure_kind": "execution_failure",
                    "source_split": source_split if (source_split := src_split) else "dev",
                })[:20]
                if pid not in failure_rows:
                    failure_rows[pid] = (
                        pid,
                        study_id,
                        src_split,
                        "execution_failure",
                        sig_hash,
                        summary_text,
                        canonical([d["diag_id"]] if isinstance(d.get("diag_id"), str) else []),
                        canonical(_scrub_json_obj({"error_type": efm.get("error_type")})),
                    )
                    seen_fm_keys.add((hid, hver, "execution_failure"))

            # Fallback for unmigrated v2 dev-refuted judgments (only when NOT dev_split_active)
            if not dev_split_active:
                for j in (store.list("judgment") or []):
                    if not isinstance(j, dict) or j.get("study_id") not in {None, study_id}:
                        continue
                    scope = j.get("scope") or ""
                    if not isinstance(scope, str) or not scope.startswith("dev"):
                        continue
                    if j.get("new_judgment") != "refuted":
                        continue
                    hid = j.get("hypothesis_id")
                    hver = j.get("hypothesis_version", 1)
                    if not isinstance(hid, str) or (hid, hver, "refuted_judgment") in seen_fm_keys:
                        continue
                    hyp_obj = hyp_map.get(hid) or {}
                    summary_text = _qualitative_failure_summary(
                        study_id,
                        hid,
                        hver,
                        "refuted_judgment",
                        hyp_obj.get("mechanism"),
                        j.get("reason"),
                        None,
                    )
                    if summary_text is None:
                        continue
                    sig_hash = digest({
                        "config_sig": hid,
                        "failure_kind": "refuted_judgment",
                        "top_feature_index": None,
                        "error_type": "refuted",
                    })
                    pid = "PAT-" + digest({
                        "study_id": study_id,
                        "hypothesis_id": hid,
                        "hypothesis_version": hver,
                        "design_id": None,
                        "revision_id": None,
                        "failure_kind": "refuted_judgment",
                        "source_split": "dev",
                    })[:20]
                    if pid not in failure_rows:
                        failure_rows[pid] = (
                            pid,
                            study_id,
                            "dev",
                            "refuted_judgment",
                            sig_hash,
                            summary_text,
                            canonical([]),
                            canonical({}),
                        )
                        seen_fm_keys.add((hid, hver, "refuted_judgment"))

            # 2. Lineage summaries
            withheld_diag_ids = (
                {
                    ds.get("diag_id")
                    for ds in diag_sidecars
                    if isinstance(ds.get("diag_id"), str) and ds.get("source_split") != "dev_diag"
                }
                if dev_split_active
                else set()
            )
            for edge in lineage_edges:
                if edge.get("study_id") not in {None, study_id}:
                    continue
                eid = edge.get("edge_id")
                src_id = edge.get("source_id")
                rel = edge.get("relation")
                tgt_id = edge.get("target_id")
                if not all(isinstance(x, str) and x for x in (eid, src_id, rel, tgt_id)):
                    continue
                if dev_split_active and (src_id in withheld_diag_ids or tgt_id in withheld_diag_ids):
                    continue
                meta = _parse_json_field(
                    edge.get("metadata") if edge.get("metadata") is not None else edge.get("metadata_json"),
                    {},
                )
                if _contains_forbidden_keys(meta) is not None or not _validate_raw_source_strings(meta):
                    continue
                if not _validate_raw_source_strings(src_id, rel, tgt_id):
                    continue
                summary_text = _safe_memory_text(
                    f"Prior study {study_id}: {src_id} {rel} {tgt_id}",
                    max_chars=240,
                )
                if summary_text is None:
                    continue
                lineage_rows[eid] = (eid, study_id, src_id, rel, tgt_id, summary_text)

            # 3. Proven summaries (qualitative only; confirmation claims marked source_split='confirmation')
            for claim in (store.list("claim") or []):
                if not isinstance(claim, dict) or claim.get("study_id") not in {None, study_id}:
                    continue
                c_status = claim.get("status")
                if c_status not in {"supported_in_scope", "boundary_supported_in_scope"}:
                    continue
                cid = claim.get("claim_id")
                hid = claim.get("hypothesis_id")
                if not isinstance(cid, str) or not isinstance(hid, str):
                    continue
                hyp_obj = hyp_map.get(hid) or {}
                mech = hyp_obj.get("mechanism")
                c_metric = claim.get("metric") or metric_name or "target"
                c_dir = claim.get("metric_direction") or metric_dir or "improved"
                if not _validate_raw_source_strings(mech, c_metric, c_dir):
                    continue
                clean_mech = _safe_memory_text(mech or hid, max_chars=120)
                if clean_mech is None:
                    continue
                qual_summary = _safe_memory_text(
                    f"Prior study {study_id} observed positive {c_dir} direction on {c_metric} for {hid}: {clean_mech}",
                    max_chars=240,
                )
                if qual_summary is None:
                    continue
                proven_rows[cid] = (
                    cid,
                    study_id,
                    "confirmation",
                    str(c_metric),
                    qual_summary,
                    canonical([cid]),
                )

            if not dev_split_active:
                for j in (store.list("judgment") or []):
                    if not isinstance(j, dict) or j.get("study_id") not in {None, study_id}:
                        continue
                    scope = j.get("scope") or ""
                    if not isinstance(scope, str) or not scope.startswith("dev"):
                        continue
                    if j.get("new_judgment") != "supported":
                        continue
                    jid = j.get("judgment_id")
                    hid = j.get("hypothesis_id")
                    if not isinstance(jid, str) or not isinstance(hid, str):
                        continue
                    hyp_obj = hyp_map.get(hid) or {}
                    mech = hyp_obj.get("mechanism")
                    if not _validate_raw_source_strings(mech, metric_name, metric_dir):
                        continue
                    clean_mech = _safe_memory_text(mech or hid, max_chars=120)
                    if clean_mech is None:
                        continue
                    qual_summary = _safe_memory_text(
                        f"Prior study {study_id} dev pattern on {metric_name or 'target'} ({metric_dir or 'improved'}) for {hid}: {clean_mech}",
                        max_chars=240,
                    )
                    if qual_summary is None:
                        continue
                    proven_rows[jid] = (
                        jid,
                        study_id,
                        "dev",
                        metric_name,
                        qual_summary,
                        canonical([jid]),
                    )

            # 4. Literature / Scoop / Fulltext anchors
            roots = (run_dir, project_path) if project_path is not None else (run_dir,)
            for kind_name, loader in (
                ("literature", load_literature_hits),
                ("scoop", load_scoop_hits),
                ("fulltext", load_fulltext_excerpts),
            ):
                try:
                    hits = loader(*roots)
                except Exception:
                    hits = []
                for hit in hits:
                    if not isinstance(hit, dict):
                        continue
                    aid = hit.get("id")
                    title = hit.get("title")
                    excerpt = hit.get("excerpt") or ""
                    if not isinstance(aid, str) or not aid:
                        continue
                    if not _validate_raw_source_strings(title, excerpt):
                        continue
                    clean_title = _safe_memory_text(title, max_chars=200)
                    if clean_title is None:
                        continue
                    anchor_rows[(aid, study_id)] = (aid, study_id, kind_name, clean_title)
        finally:
            store.close()

    # Deterministic atomic SQLite build
    studies_rows.sort(key=lambda r: r[0])
    sorted_failures = [failure_rows[k] for k in sorted(failure_rows)]
    sorted_lineage = [lineage_rows[k] for k in sorted(lineage_rows)]
    sorted_proven = [proven_rows[k] for k in sorted(proven_rows)]
    sorted_anchors = [anchor_rows[k] for k in sorted(anchor_rows)]

    tmp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex[:8]}.tmp")
    conn = sqlite3.connect(tmp_path)
    try:
        conn.executescript(_KNOWLEDGE_INDEX_DDL)
        conn.execute(f"PRAGMA user_version = {KNOWLEDGE_INDEX_SCHEMA_VERSION}")
        conn.execute(
            "INSERT OR REPLACE INTO index_meta(key, value) VALUES(?, ?)",
            ("schema", f"popper.knowledge-index/v{KNOWLEDGE_INDEX_SCHEMA_VERSION}"),
        )
        conn.executemany(
            "INSERT INTO studies(study_id, family_id, objective, metric_name, metric_direction,"
            " parent_study_id, input_identity_sha256, dataset_fingerprints_json, source_run_dir,"
            " schema_version) VALUES(?,?,?,?,?,?,?,?,?,?)",
            studies_rows,
        )
        conn.executemany(
            "INSERT INTO failure_patterns(pattern_id, study_id, source_split, failure_kind,"
            " signature_hash, summary_text, diagnostic_refs_json, pattern_json)"
            " VALUES(?,?,?,?,?,?,?,?)",
            sorted_failures,
        )
        conn.executemany(
            "INSERT INTO lineage_summaries(edge_id, study_id, source_id, relation,"
            " target_id, summary_text) VALUES(?,?,?,?,?,?)",
            sorted_lineage,
        )
        conn.executemany(
            "INSERT INTO proven_summaries(summary_id, study_id, source_split, metric_name,"
            " summary_text, anchor_ids_json) VALUES(?,?,?,?,?,?)",
            sorted_proven,
        )
        conn.executemany(
            "INSERT INTO literature_anchors(anchor_id, study_id, kind, title_or_excerpt)"
            " VALUES(?,?,?,?)",
            sorted_anchors,
        )
        conn.commit()
    except Exception:
        conn.close()
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    conn.close()
    os.replace(tmp_path, target_path)

    return {
        "schema_version": KNOWLEDGE_INDEX_SCHEMA_VERSION,
        "index_path": str(target_path),
        "studies_indexed": len(studies_rows),
        "failure_patterns": len(sorted_failures),
        "lineage_summaries": len(sorted_lineage),
        "proven_summaries": len(sorted_proven),
        "literature_anchors": len(sorted_anchors),
    }


# ---------------------------------------------------------------------------
# Read-Only Prior Query with Dataset Overlap Confirmation Stripping
# ---------------------------------------------------------------------------


def _discover_index_path(
    *,
    index_path: Path | str | None = None,
    run_dir: Path | str | None = None,
    manifest: dict[str, Any] | None = None,
) -> Path | None:
    if index_path is not None:
        return Path(index_path)
    candidates: list[Path] = []
    if run_dir is not None:
        rd = Path(run_dir).resolve()
        candidates.append(rd.parent / ".popper-index" / "knowledge.sqlite")
        candidates.append(rd.parent.parent / ".popper-index" / "knowledge.sqlite")
    if isinstance(manifest, dict) and isinstance(manifest.get("project"), str):
        proj = Path(manifest["project"]).resolve()
        candidates.append(proj / ".popper-index" / "knowledge.sqlite")
        candidates.append(proj.parent / ".popper-index" / "knowledge.sqlite")
    for cand in candidates:
        if cand.is_file() and _has_plain_ancestors(cand):
            return cand
    return None


def _prior_passes_safety(text: str, refs: list[str]) -> bool:
    if not isinstance(text, str) or not text.strip():
        return False
    if _ABS_VALUE_START_RE.search(text):
        return False
    try:
        validate_memory_text(text)
        for r in refs:
            if not isinstance(r, str) or _ABS_VALUE_START_RE.search(r):
                return False
            validate_memory_text(r)
    except ProtocolError:
        return False
    folded = text.casefold()
    for fname in _FORBIDDEN_FILENAMES:
        if fname in folded:
            return False
    for key in _FORBIDDEN_JSON_KEYS:
        if key in folded:
            return False
    return True


def _keyword_score(text: str, objective_tokens: set[str]) -> int:
    if not objective_tokens:
        return 0
    tokens = set(re.findall(r"[a-z0-9_]+", text.casefold()))
    return len(tokens & objective_tokens)


def query_knowledge_priors(
    study_id: str,
    *,
    run_dir: Path | str | None = None,
    manifest: dict[str, Any] | None = None,
    store=None,
    index_path: Path | str | None = None,
    objective: str | None = None,
    family_id: str | None = None,
    limit: int = PRIOR_MAX_ENTRIES,
) -> dict[str, Any]:
    """Read-only cross-study prior retrieval bounded to <= 6 entries / <= 1500 chars.

    Computes Study B's dataset fingerprints at query time, opens ``knowledge.sqlite``
    strictly ``?mode=ro`` (``PRAGMA query_only=ON``), strips ALL confirmation-derived
    records for overlapping studies, and tags all outputs ``"trust": "unverified_prior_memory"``.
    """
    empty_envelope: dict[str, Any] = {
        "schema": RETRIEVAL_PRIORS_SCHEMA,
        "trust": "unverified_prior_memory",
        "cannot_substitute_for_observation_or_claim": True,
        "index_present": False,
        "excluded_overlapping_studies": [],
        "priors": [],
        "truncated": False,
    }
    if type(limit) is not int:
        limit = int(limit)
    effective_limit = max(0, min(limit, PRIOR_MAX_ENTRIES))

    if manifest is None and run_dir is not None:
        m_path = Path(run_dir) / "research.json"
        if m_path.is_file() and _has_plain_ancestors(m_path):
            try:
                loaded = read_json(m_path)
                if isinstance(loaded, dict):
                    manifest = loaded
            except (OSError, ValueError, TypeError):
                manifest = None

    idx_path = _discover_index_path(index_path=index_path, run_dir=run_dir, manifest=manifest)
    if idx_path is None or not idx_path.is_file() or not _has_plain_ancestors(idx_path):
        return empty_envelope

    fps_b = set(_study_dataset_fingerprints(run_dir, manifest=manifest, store=store))
    if isinstance(family_id, str) and family_id.strip():
        fps_b.add(f"family:{family_id.strip()}")
    b_parent_study_id = None
    if isinstance(manifest, dict) and isinstance(manifest.get("followup_lineage"), dict):
        b_parent_study_id = manifest["followup_lineage"].get("parent_study_id")

    if objective is None and store is not None and hasattr(store, "get"):
        try:
            s_obj = store.get("study", study_id)
            if isinstance(s_obj, dict):
                objective = s_obj.get("question")
        except Exception:
            objective = None
    objective_tokens = (
        {tok for tok in re.findall(r"[a-z0-9_]+", objective.casefold()) if len(tok) >= 3}
        if isinstance(objective, str)
        else set()
    )

    conn = sqlite3.connect(f"{idx_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    try:
        conn.execute("PRAGMA query_only=ON")
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "studies" not in tables:
            return empty_envelope

        overlapping_studies: set[str] = set()
        for row in conn.execute(
            "SELECT study_id, family_id, parent_study_id, dataset_fingerprints_json"
            " FROM studies ORDER BY study_id"
        ).fetchall():
            a_sid, a_fid, a_parent, a_fps_raw = row
            if a_sid == study_id:
                continue
            fps_a = set(_parse_json_field(a_fps_raw, []))
            if isinstance(a_fid, str) and a_fid:
                fps_a.add(f"family:{a_fid}")
            if (fps_a & fps_b) or (a_sid == b_parent_study_id) or (a_parent == study_id):
                overlapping_studies.add(a_sid)

        candidates: list[tuple[tuple[int, int, str], dict[str, Any]]] = []

        # 1. Failure patterns (strip confirmation-sourced records on overlapping studies)
        if "failure_patterns" in tables:
            for pid, sid, src_split, fkind, _sig, summary_text, drefs_raw, _pjson in conn.execute(
                "SELECT pattern_id, study_id, source_split, failure_kind, signature_hash,"
                " summary_text, diagnostic_refs_json, pattern_json"
                " FROM failure_patterns ORDER BY study_id, pattern_id"
            ).fetchall():
                if sid == study_id:
                    continue
                is_conf = isinstance(src_split, str) and src_split.casefold().startswith("confirmation")
                if sid in overlapping_studies and is_conf:
                    continue
                if is_conf:
                    continue
                refs = [r for r in _parse_json_field(drefs_raw, []) if isinstance(r, str)][:4]
                if not _prior_passes_safety(summary_text, refs):
                    continue
                prior_id = "PRIOR-" + digest({"source_study_id": sid, "kind": "failure_pattern", "id": pid})[:16]
                score = _keyword_score(summary_text, objective_tokens)
                candidates.append((
                    (0, -score, prior_id),
                    {
                        "prior_id": prior_id,
                        "source_study_id": sid,
                        "kind": "failure_pattern",
                        "trust": "unverified_prior_memory",
                        "text": sanitize_diagnostic_text(summary_text, max_chars=220),
                        "refs": refs,
                    },
                ))

        # 2. Proven summaries (STRICTLY strip ALL confirmation-derived records for overlapping studies)
        if "proven_summaries" in tables:
            for sum_id, sid, src_split, _mname, summary_text, arefs_raw in conn.execute(
                "SELECT summary_id, study_id, source_split, metric_name, summary_text, anchor_ids_json"
                " FROM proven_summaries ORDER BY study_id, summary_id"
            ).fetchall():
                if sid == study_id:
                    continue
                is_conf = (
                    isinstance(src_split, str)
                    and src_split.casefold().startswith("confirmation")
                ) or (
                    isinstance(sum_id, str)
                    and sum_id.startswith("CLM-")
                )
                if sid in overlapping_studies and is_conf:
                    continue
                refs = [r for r in _parse_json_field(arefs_raw, []) if isinstance(r, str)][:4]
                if not _prior_passes_safety(summary_text, refs):
                    continue
                prior_id = "PRIOR-" + digest({"source_study_id": sid, "kind": "proven_summary", "id": sum_id})[:16]
                score = _keyword_score(summary_text, objective_tokens)
                candidates.append((
                    (1, -score, prior_id),
                    {
                        "prior_id": prior_id,
                        "source_study_id": sid,
                        "kind": "proven_summary",
                        "trust": "unverified_prior_memory",
                        "text": sanitize_diagnostic_text(summary_text, max_chars=220),
                        "refs": refs,
                    },
                ))

        # 3. Lineage summaries
        if "lineage_summaries" in tables:
            for eid, sid, _src, _rel, _tgt, summary_text in conn.execute(
                "SELECT edge_id, study_id, source_id, relation, target_id, summary_text"
                " FROM lineage_summaries ORDER BY study_id, edge_id"
            ).fetchall():
                if sid == study_id:
                    continue
                if not _prior_passes_safety(summary_text, []):
                    continue
                prior_id = "PRIOR-" + digest({"source_study_id": sid, "kind": "lineage_summary", "id": eid})[:16]
                score = _keyword_score(summary_text, objective_tokens)
                candidates.append((
                    (2, -score, prior_id),
                    {
                        "prior_id": prior_id,
                        "source_study_id": sid,
                        "kind": "lineage_summary",
                        "trust": "unverified_prior_memory",
                        "text": sanitize_diagnostic_text(summary_text, max_chars=220),
                        "refs": [],
                    },
                ))

        # 4. Literature / scoop / fulltext anchors
        if "literature_anchors" in tables:
            for aid, sid, _kind, title_or_excerpt in conn.execute(
                "SELECT anchor_id, study_id, kind, title_or_excerpt"
                " FROM literature_anchors ORDER BY study_id, anchor_id"
            ).fetchall():
                if sid == study_id:
                    continue
                if not _prior_passes_safety(title_or_excerpt, [aid]):
                    continue
                prior_id = "PRIOR-" + digest({"source_study_id": sid, "kind": "literature_anchor", "id": aid})[:16]
                score = _keyword_score(title_or_excerpt, objective_tokens)
                candidates.append((
                    (3, -score, prior_id),
                    {
                        "prior_id": prior_id,
                        "source_study_id": sid,
                        "kind": "literature_anchor",
                        "trust": "unverified_prior_memory",
                        "text": sanitize_diagnostic_text(title_or_excerpt, max_chars=200),
                        "refs": [aid],
                    },
                ))
    finally:
        conn.close()

    candidates.sort(key=lambda item: item[0])
    priors = [item[1] for item in candidates[:effective_limit]]
    truncated = len(candidates) > effective_limit

    result: dict[str, Any] = {
        "schema": RETRIEVAL_PRIORS_SCHEMA,
        "trust": "unverified_prior_memory",
        "cannot_substitute_for_observation_or_claim": True,
        "index_present": True,
        "excluded_overlapping_studies": sorted(overlapping_studies),
        "priors": priors,
        "truncated": truncated,
    }

    while len(canonical(result)) > PRIOR_MAX_CHARS and result["priors"]:
        result["truncated"] = True
        # First try trimming text of the last prior; if already short, drop it.
        last = result["priors"][-1]
        if len(last["text"]) > 80:
            last["text"] = last["text"][:80]
        else:
            result["priors"].pop()

    # Final safety guard in case excluded_overlapping_studies is huge (keep PRIOR_MAX_CHARS)
    if len(canonical(result)) > PRIOR_MAX_CHARS:
        result["truncated"] = True
        result["priors"] = []

    return result


__all__ = [
    "EVOLUTION_CONTEXT_MAX_BYTES",
    "EVOLUTION_CONTEXT_SCHEMA",
    "EVOLUTION_EDGES_LIMIT",
    "EVOLUTION_REFUTED_LIMIT",
    "KNOWLEDGE_INDEX_SCHEMA_VERSION",
    "PRIOR_MAX_CHARS",
    "PRIOR_MAX_ENTRIES",
    "RETRIEVAL_PRIORS_SCHEMA",
    "_study_dataset_fingerprints",
    "project_study_evolution_context",
    "query_knowledge_priors",
    "rebuild_knowledge_index",
]
