"""M12-1: Proof-Carrying Paper compiler (LaTeX + Markdown + manifest) and offline verifier."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
from pathlib import Path
import re
from typing import Any

from ..core import ProtocolError, canonical, digest, read_json, write_json
from ..literature import LiteratureGraphStore
from .ast_nodes import (
    PAPER_SCHEMA_VERSION,
    BoundCitation,
    BoundMetricValue,
    BoundTable,
    PaperDocument,
    PaperSection,
)

_METRIC_PLACEHOLDER_RE = re.compile(r"\[\[metric:([A-Za-z0-9_.:-]+)\]\]")
_CITE_PLACEHOLDER_RE = re.compile(r"\[\[cite:([A-Za-z0-9_.:-]+)\]\]")

# Detect unbound quantitative claims left in prose after stripping [[metric:...]] and [[cite:...]]
_BARE_QUANT_PATTERNS = (
    re.compile(r"\b\d+(?:\.\d+)?\s*%"),
    re.compile(r"\bp\s*[<=>≤≥]\s*0?\.\d+", re.I),
    re.compile(
        r"\b(?:mae|mse|rmse|auc|f1|pass@\d+|accuracy|precision|recall|error|loss|gain|improvement|reduction|speedup)\s*"
        r"(?:of|is|=|:|<|>|<=|>=|by)?\s*[-+]?\d+(?:\.\d+)?",
        re.I,
    ),
    re.compile(
        r"\b[-+]?\d+(?:\.\d+)?\s*(?:x\s+(?:faster|lower|higher|better|speedup)|percentage\s+points?\b|pp\b|"
        r"(?:mae|mse|rmse|auc|f1|pass@\d+|accuracy|gain|improvement|reduction)\b)",
        re.I,
    ),
)

_MECHANISM_OVERCLAIM_RE = re.compile(
    r"\b(?:proves?\s+(?:the\s+)?mechanism|definitively\s+proves?|100%\s*proven|conclusively\s+proves?|proves?\s+causality)\b",
    re.I,
)

_CORROBORATED_STATUS = "mechanistically_corroborated_within_tested_interventions"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _latex_escape(text: str) -> str:
    replacements = (
        ("\\", r"\textbackslash{}"),
        ("&", r"\&"),
        ("%", r"\%"),
        ("$", r"\$"),
        ("#", r"\#"),
        ("_", r"\_"),
        ("{", r"\{"),
        ("}", r"\}"),
        ("~", r"\textasciitilde{}"),
        ("^", r"\textasciicircum{}"),
    )
    out = text
    for old, new in replacements:
        out = out.replace(old, new)
    return out


def find_unbound_quantitative_claims(prose: str) -> list[str]:
    """Return any unbound bare quantitative claim snippets found in prose."""
    stripped = _METRIC_PLACEHOLDER_RE.sub(" ", prose)
    stripped = _CITE_PLACEHOLDER_RE.sub(" ", stripped)
    hits: list[str] = []
    for pat in _BARE_QUANT_PATTERNS:
        for match in pat.finditer(stripped):
            snippet = match.group(0).strip()
            if snippet and snippet not in hits:
                hits.append(snippet)
    return hits


@dataclass(frozen=True)
class PaperIssue:
    code: str
    path: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PaperCompileResult:
    ok: bool
    paper_id: str
    out_dir: str | None = None
    tex_path: str | None = None
    md_path: str | None = None
    manifest_path: str | None = None
    manifest_sha256: str | None = None
    issues: tuple[PaperIssue, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "paper_id": self.paper_id,
            "out_dir": self.out_dir,
            "tex_path": self.tex_path,
            "md_path": self.md_path,
            "manifest_path": self.manifest_path,
            "manifest_sha256": self.manifest_sha256,
            "issues": [i.to_dict() for i in self.issues],
        }


@dataclass(frozen=True)
class PaperVerificationResult:
    ok: bool
    paper_id: str | None = None
    manifest_sha256: str | None = None
    issues: tuple[PaperIssue, ...] = field(default_factory=tuple)
    verified_files: tuple[str, ...] = field(default_factory=tuple)
    verified_citations: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "paper_id": self.paper_id,
            "manifest_sha256": self.manifest_sha256,
            "issues": [i.to_dict() for i in self.issues],
            "verified_files": list(self.verified_files),
            "verified_citations": list(self.verified_citations),
        }


def _collect_bindings(
    doc: PaperDocument,
) -> tuple[dict[str, BoundMetricValue], dict[str, BoundCitation]]:
    metrics: dict[str, BoundMetricValue] = {}
    citations: dict[str, BoundCitation] = {}
    for sec in doc.sections:
        for m in sec.metrics:
            metrics[m.metric_id] = m
        for tbl in sec.tables:
            for row in tbl.rows:
                for cell in row:
                    if isinstance(cell, BoundMetricValue):
                        metrics[cell.metric_id] = cell
        for cit in sec.citations:
            citations[cit.cite_key] = cit
    return metrics, citations


def validate_paper_document(
    doc: PaperDocument,
    *,
    literature_store: LiteratureGraphStore | None = None,
) -> list[PaperIssue]:
    """Run all fail-closed epistemic gates on a PaperDocument before compilation or verification."""
    issues: list[PaperIssue] = []
    metrics_by_id, citations_by_key = _collect_bindings(doc)

    # 1. Mandatory limitations section
    has_limitations = any(
        sec.kind == "limitations" and bool(sec.prose.strip()) for sec in doc.sections
    )
    if not has_limitations:
        issues.append(
            PaperIssue(
                code="missing_limitations_section",
                path="sections",
                message="PaperDocument must include a non-empty 'limitations' section.",
            )
        )

    # 2. Mechanism overclaim check
    mech_corroborated = (
        doc.mechanism_verdict is not None
        and doc.mechanism_verdict.mechanism_status == _CORROBORATED_STATUS
    )

    for s_idx, sec in enumerate(doc.sections):
        sec_path = f"sections[{s_idx}]"
        # Check placeholder references exist
        for m_id in _METRIC_PLACEHOLDER_RE.findall(sec.prose):
            if m_id not in metrics_by_id:
                issues.append(
                    PaperIssue(
                        code="unknown_metric_placeholder",
                        path=f"{sec_path}.prose",
                        message=f"Prose references unbound metric placeholder [[metric:{m_id}]].",
                    )
                )
        for c_key in _CITE_PLACEHOLDER_RE.findall(sec.prose):
            if c_key not in citations_by_key:
                issues.append(
                    PaperIssue(
                        code="unknown_citation_placeholder",
                        path=f"{sec_path}.prose",
                        message=f"Prose references unbound citation placeholder [[cite:{c_key}]].",
                    )
                )
        # Check unbound bare quantitative claims
        bare_hits = find_unbound_quantitative_claims(sec.prose)
        if bare_hits:
            issues.append(
                PaperIssue(
                    code="unbound_quantitative_claim",
                    path=f"{sec_path}.prose",
                    message=(
                        f"Unbound bare quantitative claim(s) in section {sec.section_id!r}: "
                        f"{bare_hits}. Bind all quantitative numbers via [[metric:<metric_id>]] "
                        "or [[cite:<cite_key>]]."
                    ),
                )
            )
        # Check mechanism overclaim
        if not mech_corroborated and _MECHANISM_OVERCLAIM_RE.search(sec.prose):
            issues.append(
                PaperIssue(
                    code="unverified_mechanism_overclaim",
                    path=f"{sec_path}.prose",
                    message=(
                        f"Section {sec.section_id!r} claims mechanism proof without a corroborated "
                        f"MechanismVerdict ({_CORROBORATED_STATUS!r})."
                    ),
                )
            )

    # 3. Literature citation cryptographic verification
    if literature_store is not None:
        for c_key in sorted(citations_by_key):
            cit = citations_by_key[c_key]
            ref = literature_store.verify_claim_reference(
                cit.claim_id,
                expected_span_sha256=cit.span_sha256,
                expected_ft_id=cit.ft_id,
            )
            if not ref.get("ok"):
                issues.append(
                    PaperIssue(
                        code="unverified_citation",
                        path=f"citations.{c_key}",
                        message=(
                            f"Citation {c_key!r} (claim_id={cit.claim_id!r}) failed literature "
                            f"grounding verification: {ref.get('reason')}."
                        ),
                    )
                )

    return issues


def _render_prose_md(
    prose: str,
    metrics: dict[str, BoundMetricValue],
    citations: dict[str, BoundCitation],
) -> str:
    def _rep_metric(match: re.Match[str]) -> str:
        m = metrics[match.group(1)]
        return f"{m.value:g} {m.unit} [[ev:{m.metric_id}|obs:{m.observation_id}|rcpt:{m.receipt_sha256[:12]}]]"

    def _rep_cite(match: re.Match[str]) -> str:
        c = citations[match.group(1)]
        return f"[[ref:{c.cite_key}|{c.ft_id}|{c.span_sha256[:12]}]]"

    out = _METRIC_PLACEHOLDER_RE.sub(_rep_metric, prose)
    out = _CITE_PLACEHOLDER_RE.sub(_rep_cite, out)
    return out


def _render_prose_tex(
    prose: str,
    metrics: dict[str, BoundMetricValue],
    citations: dict[str, BoundCitation],
) -> str:
    # Tokenize placeholders before escaping LaTeX special characters
    tokens: list[tuple[str, str]] = []

    def _stash_metric(match: re.Match[str]) -> str:
        m = metrics[match.group(1)]
        idx = len(tokens)
        rendered = f"{m.value:g}~{_latex_escape(m.unit)}"
        tokens.append((f"@@METRIC{idx}@@", rendered))
        return f"@@METRIC{idx}@@"

    def _stash_cite(match: re.Match[str]) -> str:
        c = citations[match.group(1)]
        idx = len(tokens)
        tokens.append((f"@@CITE{idx}@@", f"\\cite{{{c.cite_key}}}"))
        return f"@@CITE{idx}@@"

    staged = _METRIC_PLACEHOLDER_RE.sub(_stash_metric, prose)
    staged = _CITE_PLACEHOLDER_RE.sub(_stash_cite, staged)
    escaped = _latex_escape(staged)
    for key, val in tokens:
        escaped = escaped.replace(key, val)
    return escaped


def render_manuscript_md(doc: PaperDocument) -> str:
    metrics, citations = _collect_bindings(doc)
    lines: list[str] = [
        f"# {doc.title}",
        "",
        f"**Authors:** {', '.join(doc.authors)}",
        f"**Paper ID:** `{doc.paper_id}`",
        "",
    ]
    if doc.mechanism_verdict is not None:
        mv = doc.mechanism_verdict
        lines.append(
            f"**Mechanism Status:** `{mv.mechanism_status}` "
            f"(program=`{mv.program_id}`, verdict=`{mv.verdict_sha256[:16]}`)"
        )
        lines.append("")

    for sec in doc.sections:
        lines.append(f"## {sec.heading}")
        lines.append("")
        lines.append(_render_prose_md(sec.prose, metrics, citations))
        lines.append("")
        for tbl in sec.tables:
            lines.append(f"**Table ({tbl.table_id}):** {tbl.caption}")
            lines.append("")
            lines.append("| " + " | ".join(tbl.headers) + " |")
            lines.append("| " + " | ".join(["---"] * len(tbl.headers)) + " |")
            for row in tbl.rows:
                rendered_cells = []
                for cell in row:
                    if isinstance(cell, BoundMetricValue):
                        rendered_cells.append(
                            f"{cell.value:g} {cell.unit} [[ev:{cell.metric_id}|obs:{cell.observation_id}]]"
                        )
                    else:
                        rendered_cells.append(str(cell))
                lines.append("| " + " | ".join(rendered_cells) + " |")
            lines.append("")
        for fig in sec.figures:
            lines.append(
                f"**Figure ({fig.figure_id}):** {fig.caption} "
                f"(obs={', '.join(fig.observation_ids)}, data_sha256=`{fig.series_data_sha256[:16]}`, script=`{fig.script_ref}`)"
            )
            lines.append("")

    if citations:
        lines.append("## Verified References")
        lines.append("")
        for key in sorted(citations):
            c = citations[key]
            lines.append(
                f"- `{c.cite_key}`: `ft_id={c.ft_id}`, `claim_id={c.claim_id}`, "
                f"`span_sha256={c.span_sha256}` — \"{c.verbatim_excerpt}\""
            )
        lines.append("")
    return "\n".join(lines)


def render_manuscript_tex(doc: PaperDocument) -> str:
    metrics, citations = _collect_bindings(doc)
    lines: list[str] = [
        r"\documentclass{article}",
        r"\usepackage[utf8]{inputenc}",
        r"\usepackage{booktabs}",
        f"\\title{{{_latex_escape(doc.title)}}}",
        f"\\author{{{_latex_escape(', '.join(doc.authors))}}}",
        r"\begin{document}",
        r"\maketitle",
        "",
    ]
    for sec in doc.sections:
        lines.append(f"\\section{{{_latex_escape(sec.heading)}}}")
        lines.append(_render_prose_tex(sec.prose, metrics, citations))
        lines.append("")
        for tbl in sec.tables:
            col_spec = "l" * len(tbl.headers)
            lines.append(r"\begin{table}[h]")
            lines.append(r"\centering")
            lines.append(f"\\caption{{{_latex_escape(tbl.caption)}}}")
            lines.append(f"\\begin{{tabular}}{{{col_spec}}}")
            lines.append(r"\toprule")
            lines.append(" & ".join(_latex_escape(h) for h in tbl.headers) + r" \\")
            lines.append(r"\midrule")
            for row in tbl.rows:
                rendered_cells = []
                for cell in row:
                    if isinstance(cell, BoundMetricValue):
                        rendered_cells.append(f"{cell.value:g}~{_latex_escape(cell.unit)}")
                    else:
                        rendered_cells.append(_latex_escape(str(cell)))
                lines.append(" & ".join(rendered_cells) + r" \\")
            lines.append(r"\bottomrule")
            lines.append(r"\end{tabular}")
            lines.append(r"\end{table}")
            lines.append("")

    if citations:
        lines.append(r"\begin{thebibliography}{99}")
        for key in sorted(citations):
            c = citations[key]
            lines.append(
                f"\\bibitem{{{c.cite_key}}} "
                f"{_latex_escape(c.ft_id)} ({_latex_escape(c.claim_id)}, "
                f"sha256={c.span_sha256[:16]}): {_latex_escape(c.verbatim_excerpt)}"
            )
        lines.append(r"\end{thebibliography}")
        lines.append("")
    lines.append(r"\end{document}")
    lines.append("")
    return "\n".join(lines)


class ProofCarryingPaperCompiler:
    """Compiles a cryptographically bound PaperDocument into LaTeX, Markdown, and a signed manifest."""

    def compile(
        self,
        doc: PaperDocument | dict[str, Any],
        out_dir: str | Path,
        *,
        literature_store: LiteratureGraphStore | None = None,
    ) -> PaperCompileResult:
        parsed = doc if isinstance(doc, PaperDocument) else PaperDocument.model_validate(doc)
        issues = validate_paper_document(parsed, literature_store=literature_store)
        if issues:
            return PaperCompileResult(
                ok=False,
                paper_id=parsed.paper_id,
                issues=tuple(issues),
            )

        target_dir = Path(out_dir).resolve()
        target_dir.mkdir(parents=True, exist_ok=True)

        tex_text = render_manuscript_tex(parsed)
        md_text = render_manuscript_md(parsed)
        ast_text = canonical(parsed.to_dict())

        tex_bytes = tex_text.encode("utf-8")
        md_bytes = md_text.encode("utf-8")
        ast_bytes = ast_text.encode("utf-8")

        tex_path = target_dir / "manuscript.tex"
        md_path = target_dir / "manuscript.md"
        ast_path = target_dir / "paper_ast.json"
        manifest_path = target_dir / "paper-manifest.json"

        tex_path.write_bytes(tex_bytes)
        md_path.write_bytes(md_bytes)
        ast_path.write_bytes(ast_bytes)

        metrics, citations = _collect_bindings(parsed)
        figures = [fig.to_dict() for sec in parsed.sections for fig in sec.figures]

        manifest_body = {
            "schema_version": PAPER_SCHEMA_VERSION,
            "paper_id": parsed.paper_id,
            "title": parsed.title,
            "files": {
                "manuscript.tex": _sha256_bytes(tex_bytes),
                "manuscript.md": _sha256_bytes(md_bytes),
                "paper_ast.json": _sha256_bytes(ast_bytes),
            },
            "bound_metrics": [metrics[k].to_dict() for k in sorted(metrics)],
            "bound_citations": [citations[k].to_dict() for k in sorted(citations)],
            "bound_figures": figures,
            "mechanism_verdict": (
                parsed.mechanism_verdict.to_dict() if parsed.mechanism_verdict is not None else None
            ),
            "proof_bundle_sha256": parsed.proof_bundle_sha256,
        }
        manifest_sha = digest(manifest_body)
        manifest = {**manifest_body, "manifest_sha256": manifest_sha}
        write_json(manifest_path, manifest)

        return PaperCompileResult(
            ok=True,
            paper_id=parsed.paper_id,
            out_dir=str(target_dir),
            tex_path=str(tex_path),
            md_path=str(md_path),
            manifest_path=str(manifest_path),
            manifest_sha256=manifest_sha,
            issues=(),
        )


def verify_compiled_paper(
    paper_dir: str | Path,
    *,
    literature_store: LiteratureGraphStore | None = None,
) -> PaperVerificationResult:
    """Offline tamper-evident verification of a compiled proof-carrying paper directory."""
    root = Path(paper_dir).resolve()
    issues: list[PaperIssue] = []
    manifest_path = root / "paper-manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return PaperVerificationResult(
            ok=False,
            issues=(PaperIssue("missing_manifest", "paper-manifest.json", "paper-manifest.json is missing."),),
        )
    try:
        manifest = read_json(manifest_path)
    except Exception as exc:
        return PaperVerificationResult(
            ok=False,
            issues=(PaperIssue("corrupt_manifest", "paper-manifest.json", f"Invalid JSON: {exc}"),),
        )
    if not isinstance(manifest, dict) or manifest.get("schema_version") != PAPER_SCHEMA_VERSION:
        return PaperVerificationResult(
            ok=False,
            issues=(PaperIssue("invalid_manifest_schema", "paper-manifest.json", "Unsupported manifest schema."),),
        )

    paper_id = manifest.get("paper_id") if isinstance(manifest.get("paper_id"), str) else None
    recorded_sha = manifest.get("manifest_sha256")
    body = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    recomputed_sha = digest(body)
    if recorded_sha != recomputed_sha:
        issues.append(
            PaperIssue(
                code="manifest_sha256_mismatch",
                path="paper-manifest.json",
                message="paper-manifest.json manifest_sha256 does not match recomputed digest (tampered).",
            )
        )

    files_map = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    verified_files: list[str] = []
    required_files = ("manuscript.tex", "manuscript.md", "paper_ast.json")
    raw_contents: dict[str, bytes] = {}
    for fname in required_files:
        fpath = root / fname
        expected_hash = files_map.get(fname)
        if not fpath.is_file() or fpath.is_symlink():
            issues.append(PaperIssue("missing_file", fname, f"Required compiled file missing: {fname}"))
            continue
        raw = fpath.read_bytes()
        raw_contents[fname] = raw
        actual_hash = _sha256_bytes(raw)
        if actual_hash != expected_hash:
            issues.append(
                PaperIssue(
                    code="file_sha256_mismatch",
                    path=fname,
                    message=f"{fname} SHA-256 mismatch (expected {expected_hash}, got {actual_hash}).",
                )
            )
        else:
            verified_files.append(fname)

    verified_citations: list[str] = []
    if "paper_ast.json" in raw_contents:
        try:
            ast_obj = read_json(root / "paper_ast.json")
            doc = PaperDocument.model_validate(ast_obj)
        except Exception as exc:
            issues.append(PaperIssue("invalid_ast", "paper_ast.json", f"AST validation failed: {exc}"))
            doc = None

        if doc is not None:
            # Re-run all epistemic gates (bare numbers, limitations, overclaim, literature grounding)
            gate_issues = validate_paper_document(doc, literature_store=literature_store)
            issues.extend(gate_issues)

            # Verify deterministic re-rendering matches on-disk .tex and .md byte-for-byte
            if "manuscript.tex" in raw_contents:
                expected_tex = render_manuscript_tex(doc).encode("utf-8")
                if raw_contents["manuscript.tex"] != expected_tex:
                    issues.append(
                        PaperIssue(
                            code="tex_render_mismatch",
                            path="manuscript.tex",
                            message="manuscript.tex does not match deterministic rendering of paper_ast.json.",
                        )
                    )
            if "manuscript.md" in raw_contents:
                expected_md = render_manuscript_md(doc).encode("utf-8")
                if raw_contents["manuscript.md"] != expected_md:
                    issues.append(
                        PaperIssue(
                            code="md_render_mismatch",
                            path="manuscript.md",
                            message="manuscript.md does not match deterministic rendering of paper_ast.json.",
                        )
                    )
            _, cits = _collect_bindings(doc)
            if not any(i.code == "unverified_citation" for i in gate_issues):
                verified_citations = sorted(cits.keys())

    return PaperVerificationResult(
        ok=len(issues) == 0,
        paper_id=paper_id,
        manifest_sha256=recomputed_sha,
        issues=tuple(issues),
        verified_files=tuple(verified_files),
        verified_citations=tuple(verified_citations),
    )


__all__ = [
    "PaperCompileResult",
    "PaperIssue",
    "PaperVerificationResult",
    "ProofCarryingPaperCompiler",
    "find_unbound_quantitative_claims",
    "render_manuscript_md",
    "render_manuscript_tex",
    "validate_paper_document",
    "verify_compiled_paper",
]
